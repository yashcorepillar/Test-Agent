"""Local web UI for BuildCrew (`buildcrew ui`).

Thin, dependency-free HTTP layer over the same CLI commands, so the UI and the CLI cannot drift.

Security model (this server can start agents that run code, so it is locked down):
  * binds to loopback only unless --allow-remote is given (and then it warns: no TLS, put it behind HTTPS + auth)
  * every /api call needs a random per-start token (X-BuildCrew-Token header, constant-time compare)
  * Host header allow-list (blocks DNS rebinding); Origin must match Host on writes
  * JSON-only bodies with a size cap; strict input validation; repo path must be a git repo (optionally under --allowed-root)
  * no shell: child processes get an argument list; run ids / job ids are validated against fixed patterns
  * secrets are accepted only for a fixed allow-list of variable names, kept in process memory, never returned or logged
  * all process output shown in the page is passed through secscout's redactor
  * strict CSP (no inline script or style), no CORS, no caching of API responses
  * one active job at a time (the agents spend money)
"""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from buildcrew import __version__
from buildcrew.config import CrewConfig, load_config
from buildcrew.orchestrator.state import RunStore
from buildcrew.sandbox import worktree as wt

try:  # the redactor ships with secscout; fall back to a coarse mask so output is never shown raw
    from secscout.redact import redact_text
except ImportError:  # pragma: no cover
    def redact_text(text: str) -> str:
        return re.sub(r"(sk-|tk_)[A-Za-z0-9_\-]{8,}", "[REDACTED]", text)

STATIC_DIR = Path(__file__).parent / "static"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
}
MAX_BODY = 64 * 1024
LOG_TAIL_CHARS = 20_000
RUN_ID_RE = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{4}$")
JOB_ID_RE = re.compile(r"^[0-9a-f]{12}$")
RUN_LINE_RE = re.compile(r"run (\d{8}-\d{6}-[0-9a-f]{4}) on ")
LOOPBACK = {"127.0.0.1", "localhost", "[::1]", "::1"}
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass
class Job:
    job_id: str
    kind: str
    args: list[str]
    log_path: Path
    proc: subprocess.Popen[bytes]
    started: float = field(default_factory=time.time)
    stopped: bool = False

    @property
    def exit_code(self) -> int | None:
        return self.proc.poll()


def _kill_tree(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=15, check=False)
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (OSError, subprocess.SubprocessError):
        proc.terminate()


class UiApp:
    def __init__(self, cfg: CrewConfig, token: str, allowed_hosts: set[str], allowed_root: Path | None = None,
                 config_path: str | None = None) -> None:
        self.cfg = cfg
        self.token = token
        self.allowed_hosts = {h.lower() for h in allowed_hosts}
        self.allowed_root = allowed_root.resolve() if allowed_root else None
        self.config_path = config_path
        self.store = RunStore(cfg.resolved_runs_dir())
        self.work_dir = cfg.resolved_runs_dir() / "_ui"
        (self.work_dir / "tasks").mkdir(parents=True, exist_ok=True)
        (self.work_dir / "logs").mkdir(parents=True, exist_ok=True)
        self.jobs: dict[str, Job] = {}
        self.lock = threading.Lock()
        self.secret_names = (cfg.tracing.endpoint_env, cfg.tracing.key_env, "ANTHROPIC_API_KEY")

    # ---- helpers -------------------------------------------------------------------------------------------
    def _cli(self, *args: str) -> list[str]:
        cmd = [sys.executable, "-m", "buildcrew.cli", *args]
        return cmd

    def _with_config(self, args: list[str]) -> list[str]:
        return [*args, "--config", self.config_path] if self.config_path else args

    def _child_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        return env

    def validate_repo(self, raw: Any) -> Path:
        if not isinstance(raw, str) or not raw.strip() or len(raw) > 1024 or "\x00" in raw:
            raise ApiError(400, "repo must be a folder path")
        path = Path(raw.strip()).expanduser().resolve()
        if not path.is_dir():
            raise ApiError(400, f"folder not found: {path}")
        if self.allowed_root and not (path == self.allowed_root or self.allowed_root in path.parents):
            raise ApiError(400, f"repo must be under {self.allowed_root}")
        if not wt.is_git_repo(path):
            raise ApiError(400, f"{path} is not a git repository")
        top = Path(wt.git(path, "rev-parse", "--show-toplevel").strip()).resolve()
        if top != path:  # a subfolder of some repo would silently run on the parent repo
            raise ApiError(400, f"pick the repository's root folder: {top}")
        return path

    @staticmethod
    def _text(value: Any, name: str, limit: int, required: bool = False) -> str:
        if value is None:
            value = ""
        if not isinstance(value, str):
            raise ApiError(400, f"{name} must be text")
        value = value.replace("\x00", "").strip()
        if required and not value:
            raise ApiError(400, f"{name} is required")
        if len(value) > limit:
            raise ApiError(400, f"{name} is too long (max {limit} characters)")
        return value

    def _lines(self, value: Any, name: str, max_items: int, required: bool = False) -> list[str]:
        if value is None:
            value = []
        if isinstance(value, str):
            value = value.splitlines()
        if not isinstance(value, list):
            raise ApiError(400, f"{name} must be a list")
        out = [self._text(v, name, 500) for v in value if isinstance(v, str) and v.strip()]
        if len(out) > max_items:
            raise ApiError(400, f"{name}: at most {max_items} items")
        if required and not out:
            raise ApiError(400, f"{name}: add at least one item")
        return out

    def build_task_markdown(self, body: dict[str, Any]) -> str:
        def one_line(s: str) -> str:
            return re.sub(r"\s+", " ", s.lstrip("# ").strip())

        def prose(s: str) -> str:  # a stray '#' heading in free text would be parsed as a new section
            return "\n".join(line.lstrip("#").lstrip() if line.lstrip().startswith("#") else line for line in s.splitlines())

        title = one_line(self._text(body.get("title"), "title", 120, required=True))
        goal = prose(self._text(body.get("goal"), "goal", 4000, required=True))
        criteria = [one_line(c) for c in self._lines(body.get("criteria"), "criteria", 30, required=True)]
        constraints = [one_line(c) for c in self._lines(body.get("constraints"), "constraints", 30)]
        notes = prose(self._text(body.get("notes"), "notes", 4000))
        md = [f"# {title}", "", "## Goal", goal, "", "## Acceptance criteria", *[f"- {c}" for c in criteria]]
        if constraints:
            md += ["", "## Constraints", *[f"- {c}" for c in constraints]]
        if notes:
            md += ["", "## Notes", notes]
        return "\n".join(md) + "\n"

    # ---- read endpoints ------------------------------------------------------------------------------------
    def env_status(self) -> dict[str, Any]:
        def importable(name: str) -> bool:
            try:
                __import__(name)
                return True
            except ImportError:
                return False

        return {
            "version": __version__,
            "secrets": {name: bool(os.environ.get(name)) for name in self.secret_names},
            "checks": {"git": bool(shutil.which("git")), "claude_agent_sdk": importable("claude_agent_sdk"),
                       "secscout": importable("secscout")},
            "runs_dir": str(self.store.runs_dir),
            "allowed_root": str(self.allowed_root) if self.allowed_root else None,
            "tracing_endpoint_var": self.cfg.tracing.endpoint_env,
            "tracing_key_var": self.cfg.tracing.key_env,
        }

    def list_runs(self) -> list[dict[str, Any]]:
        return [
            {"run_id": s.run_id, "status": s.status.value, "cost_usd": round(s.total_cost_usd, 4), "title": s.task.title[:120],
             "updated_at": str(s.updated_at)}
            for s in self.store.list()[:50]
        ]

    def run_detail(self, run_id: str) -> dict[str, Any]:
        if not RUN_ID_RE.match(run_id):
            raise ApiError(400, "bad run id")
        try:
            s = self.store.load(run_id)
        except FileNotFoundError as exc:
            raise ApiError(404, "no such run") from exc
        return {
            "run_id": s.run_id, "status": s.status.value, "phase": s.phase, "cost_usd": round(s.total_cost_usd, 4),
            "title": s.task.title, "repo": s.repo, "branch": s.branch, "blocked_reason": redact_text(s.blocked_reason or ""),
            "trace_id": s.trace_ids[-1] if s.trace_ids else "",
            "stages": [{"stage": x.stage, "iteration": x.iteration, "ok": x.ok, "turns": x.turns,
                        "cost_usd": round(x.cost_usd, 4),
                        "error": redact_text(x.error[:200])} for x in s.stages],
            "gates": [{"name": g.name, "passed": g.passed} for g in s.gates[-12:]],
            "summary_file": str(self.store.dir(s.run_id) / "RUN-SUMMARY.md"),
        }

    def _log_tail(self, path: Path) -> str:
        try:
            data = path.read_bytes()[-LOG_TAIL_CHARS * 2:]
        except OSError:
            return ""
        return redact_text(data.decode("utf-8", errors="replace")[-LOG_TAIL_CHARS:])

    def job_view(self, job: Job) -> dict[str, Any]:
        log = self._log_tail(job.log_path)
        m = RUN_LINE_RE.search(log)
        code = job.exit_code
        return {
            "job_id": job.job_id, "kind": job.kind, "running": code is None, "exit_code": code, "stopped": job.stopped,
            "run_id": m.group(1) if m else None, "log": log, "elapsed_s": int(time.time() - job.started),
        }

    def get_job(self, job_id: str) -> Job:
        if not JOB_ID_RE.match(job_id):
            raise ApiError(400, "bad job id")
        job = self.jobs.get(job_id)
        if not job:
            raise ApiError(404, "no such job")
        return job

    def active_job(self) -> Job | None:
        return next((j for j in self.jobs.values() if j.exit_code is None), None)

    # ---- write endpoints -----------------------------------------------------------------------------------
    def set_secrets(self, body: dict[str, Any]) -> dict[str, Any]:
        values = body.get("values")
        if not isinstance(values, dict) or not values:
            raise ApiError(400, "values must be an object")
        for name, value in values.items():
            if name not in self.secret_names:
                raise ApiError(400, f"not an allowed variable: {name}")
            if not isinstance(value, str) or not value.strip() or len(value) > 4096 or re.search(r"[\r\n\x00]", value):
                raise ApiError(400, f"invalid value for {name}")
        for name, value in values.items():
            os.environ[name] = value.strip()
        return {"secrets": {n: bool(os.environ.get(n)) for n in self.secret_names}}

    def clear_secret(self, body: dict[str, Any]) -> dict[str, Any]:
        name = body.get("name")
        if name not in self.secret_names:
            raise ApiError(400, "not an allowed variable")
        os.environ.pop(name, None)
        return {"secrets": {n: bool(os.environ.get(n)) for n in self.secret_names}}

    def exec_short(self, args: list[str], timeout: int) -> dict[str, Any]:
        if (job := self.active_job()) and job.kind == "run":
            raise ApiError(409, "a run is in progress; wait for it to finish")
        try:
            done = subprocess.run(self._cli(*self._with_config(args)), capture_output=True, timeout=timeout,
                                  env=self._child_env(),
                                  stdin=subprocess.DEVNULL, check=False)
        except subprocess.TimeoutExpired:
            return {"exit_code": None, "output": f"timed out after {timeout}s"}
        out = (done.stdout + done.stderr).decode("utf-8", errors="replace")
        return {"exit_code": done.returncode, "output": redact_text(out[-LOG_TAIL_CHARS:])}

    def trace_check(self) -> dict[str, Any]:
        return self.exec_short(["trace-check"], 60)

    def doctor(self, body: dict[str, Any]) -> dict[str, Any]:
        args = ["doctor"]
        if body.get("repo"):
            args += ["--repo", str(self.validate_repo(body["repo"]))]
        if body.get("live") is True:
            args.append("--live")
        return self.exec_short(args, 180)

    def start_job(self, kind: str, args: list[str]) -> dict[str, Any]:
        with self.lock:
            if self.active_job():
                raise ApiError(409, "another job is already running")
            job_id = secrets.token_hex(6)
            log_path = self.work_dir / "logs" / f"{job_id}.log"
            logf = log_path.open("wb")
            kwargs: dict[str, Any] = {"start_new_session": True} if os.name != "nt" else {}
            try:
                proc = subprocess.Popen(self._cli(*self._with_config(args)), stdout=logf, stderr=subprocess.STDOUT,
                                        stdin=subprocess.DEVNULL, env=self._child_env(), **kwargs)
            finally:
                logf.close()
            job = Job(job_id, kind, args, log_path, proc)
            self.jobs[job_id] = job
        return self.job_view(job)

    def start_run(self, body: dict[str, Any]) -> dict[str, Any]:
        repo = self.validate_repo(body.get("repo"))
        markdown = self.build_task_markdown(body)
        task_file = self.work_dir / "tasks" / f"{secrets.token_hex(6)}.md"
        task_file.write_text(markdown, encoding="utf-8")
        return self.start_job("run", ["run", "--repo", str(repo), "--task", str(task_file)])

    def resume_run(self, run_id: str, body: dict[str, Any]) -> dict[str, Any]:
        self.run_detail(run_id)
        args = ["resume", run_id]
        if body.get("reset_retries") is True:
            args.append("--reset-retries")
        return self.start_job("run", args)

    def approve(self, run_id: str, body: dict[str, Any]) -> dict[str, Any]:
        self.run_detail(run_id)
        note = self._text(body.get("note"), "note", 500)
        return self.exec_short(["approve", run_id, "--note", note], 30)

    def reject(self, run_id: str, body: dict[str, Any]) -> dict[str, Any]:
        self.run_detail(run_id)
        reason = self._text(body.get("reason"), "reason", 500, required=True)
        return self.exec_short(["reject", run_id, "--reason", reason], 30)

    def stop_job(self, job_id: str) -> dict[str, Any]:
        job = self.get_job(job_id)
        job.stopped = True
        _kill_tree(job.proc)
        return self.job_view(job)


class Handler(BaseHTTPRequestHandler):
    server_version = "BuildCrewUI"
    sys_version = ""
    app: UiApp  # set on the subclass created in make_server

    # silence default access log (it would print request lines on the console)
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    # ---- plumbing ------------------------------------------------------------------------------------------
    def _send(self, status: int, body: bytes, content_type: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", CSP)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: Any) -> None:
        self._send(status, json.dumps(payload).encode("utf-8"), "application/json; charset=utf-8")

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").lower()
        name = host.rsplit(":", 1)[0] if not host.endswith("]") else host.split("]")[0] + "]"
        return host in self.app.allowed_hosts or name in self.app.allowed_hosts

    def _authorized(self) -> bool:
        supplied = self.headers.get("X-BuildCrew-Token", "")
        return hmac.compare_digest(supplied.encode(), self.app.token.encode())

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        return (urlsplit(origin).netloc or "").lower() == (self.headers.get("Host") or "").lower()

    def _read_json(self) -> dict[str, Any]:
        if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
            raise ApiError(415, "Content-Type must be application/json")
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError as exc:
            raise ApiError(400, "bad Content-Length") from exc
        if length < 0 or length > MAX_BODY:
            raise ApiError(413, "request body too large")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw or b"{}")
        except ValueError as exc:
            raise ApiError(400, "invalid JSON") from exc
        if not isinstance(data, dict):
            raise ApiError(400, "JSON body must be an object")
        return data

    def _dispatch(self, method: str) -> None:
        try:
            if not self._host_ok():
                raise ApiError(403, "host not allowed")
            path = urlsplit(self.path).path
            if method == "GET" and path in STATIC_FILES:
                name, ctype = STATIC_FILES[path]
                self._send(HTTPStatus.OK, (STATIC_DIR / name).read_bytes(), ctype)
                return
            if not path.startswith("/api/"):
                raise ApiError(404, "not found")
            if not self._authorized():
                raise ApiError(401, "missing or wrong token")
            if method == "POST" and not self._origin_ok():
                raise ApiError(403, "cross-origin request refused")
            body = self._read_json() if method == "POST" else {}
            self._json(HTTPStatus.OK, self._route(method, path, body))
        except ApiError as exc:
            self._json(exc.status, {"error": exc.message})
        except Exception as exc:  # noqa: BLE001 - never leak internals to the browser
            print(f"ui error: {type(exc).__name__}", file=sys.stderr)
            self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error"})

    def _route(self, method: str, path: str, body: dict[str, Any]) -> Any:
        app = self.app
        parts = path.strip("/").split("/")  # ["api", ...]
        if method == "GET":
            if parts == ["api", "env"]:
                return app.env_status()
            if parts == ["api", "runs"]:
                return {"runs": app.list_runs(), "active_job": (j := app.active_job()) and j.job_id}
            if len(parts) == 3 and parts[1] == "runs":
                return app.run_detail(parts[2])
            if len(parts) == 3 and parts[1] == "jobs":
                return app.job_view(app.get_job(parts[2]))
        else:
            if parts == ["api", "env"]:
                return app.set_secrets(body)
            if parts == ["api", "env", "clear"]:
                return app.clear_secret(body)
            if parts == ["api", "trace-check"]:
                return app.trace_check()
            if parts == ["api", "doctor"]:
                return app.doctor(body)
            if parts == ["api", "runs"]:
                return app.start_run(body)
            if len(parts) == 4 and parts[1] == "runs":
                action = {"resume": app.resume_run, "approve": app.approve, "reject": app.reject}.get(parts[3])
                if action:
                    return action(parts[2], body)
            if len(parts) == 4 and parts[1] == "jobs" and parts[3] == "stop":
                return app.stop_job(parts[2])
        raise ApiError(404, "not found")

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._send(HTTPStatus.METHOD_NOT_ALLOWED, b'{"error":"method not allowed"}', "application/json")

    do_DELETE = do_PATCH = do_PUT


def make_server(host: str, port: int, app: UiApp) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"app": app})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server


def serve(host: str = "127.0.0.1", port: int = 8765, *, allow_remote: bool = False, extra_hosts: list[str] | None = None,
          allowed_root: str | None = None, config_path: str | None = None, open_browser: bool = False) -> int:
    is_loopback = host in LOOPBACK
    if not is_loopback and not allow_remote:
        print(f"refusing to bind {host}: pass --allow-remote (and --allow-host <public name>) if you mean it", file=sys.stderr)
        return 64
    cfg = load_config(config_path)
    allowed = set()
    for h in ("127.0.0.1", "localhost", "[::1]"):
        allowed |= {h, f"{h}:{port}"}
    for h in extra_hosts or []:
        allowed |= {h.lower(), f"{h.lower()}:{port}"}
    token = secrets.token_urlsafe(32)
    app = UiApp(cfg, token, allowed, Path(allowed_root) if allowed_root else None, config_path)
    server = make_server(host, port, app)
    url = f"http://{'localhost' if is_loopback else host}:{server.server_port}/#token={token}"
    print(f"BuildCrew UI {__version__}\n  open: {url}\n  (the token changes every start; keep this URL private; Ctrl+C to stop)")
    if not is_loopback:
        print("  WARNING: remote bind. This server has no TLS. Put it behind HTTPS and your own sign-in (Azure Front Door / "
              "Container Apps auth), and restrict network access.", file=sys.stderr)
    if open_browser:
        import webbrowser

        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopping")
    finally:
        for job in list(app.jobs.values()):
            if job.exit_code is None:
                print(f"stopping running job {job.job_id}")
                _kill_tree(job.proc)
        server.server_close()
    return 0
