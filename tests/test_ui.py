"""Web UI: auth, host/origin checks, validation, secrets handling, jobs, static assets."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from buildcrew.ui.server import STATIC_DIR, UiApp, make_server

from .helpers import make_cfg, make_repo

TOKEN = "test-token-123"


@pytest.fixture()
def ui(tmp_path, monkeypatch):
    for name in ("BUILDCREW_TRACE_ENDPOINT", "BUILDCREW_TRACING_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    cfg = make_cfg(tmp_path)
    app = UiApp(cfg, TOKEN, {"127.0.0.1", "localhost"}, allowed_root=tmp_path)
    server = make_server("127.0.0.1", 0, app)
    app.allowed_hosts |= {f"127.0.0.1:{server.server_port}", f"localhost:{server.server_port}"}
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{server.server_port}"
    yield app, base, tmp_path
    server.shutdown()
    server.server_close()
    for job in app.jobs.values():
        if job.exit_code is None:
            job.proc.kill()


def call(base: str, method: str, path: str, body=None, token: str | None = TOKEN, headers: dict | None = None):
    h = {"Content-Type": "application/json", **(headers or {})}
    if token is not None:
        h["X-BuildCrew-Token"] = token
    data = json.dumps(body).encode() if body is not None else (b"{}" if method == "POST" else None)
    req = urllib.request.Request(base + path, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read() or b"{}"), r.headers
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}"), e.headers


def test_static_assets_served_with_security_headers(ui):
    _, base, _ = ui
    for path, ctype in (("/", "text/html"), ("/app.js", "text/javascript"), ("/app.css", "text/css")):
        with urllib.request.urlopen(base + path, timeout=10) as r:
            assert r.status == 200 and r.headers["Content-Type"].startswith(ctype)
            assert "script-src 'self'" in r.headers["Content-Security-Policy"]
            assert r.headers["X-Content-Type-Options"] == "nosniff"
            assert r.headers["Cache-Control"] == "no-store"


def test_page_has_no_inline_script_or_innerhtml():
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert "onclick=" not in html and "<script>" not in html and "style=" not in html
    assert "innerHTML" not in js and "eval(" not in js and "document.write" not in js


def test_api_requires_token(ui):
    _, base, _ = ui
    assert call(base, "GET", "/api/env", token=None)[0] == 401
    assert call(base, "GET", "/api/env", token="wrong")[0] == 401
    assert call(base, "GET", "/api/env")[0] == 200


def test_bad_host_header_rejected(ui):
    _, base, _ = ui
    code, body, _ = call(base, "GET", "/api/env", headers={"Host": "evil.example.com"})
    assert code == 403, body


def test_cross_origin_post_rejected(ui):
    _, base, _ = ui
    code, _, _ = call(base, "POST", "/api/env", {"values": {"ANTHROPIC_API_KEY": "sk-x"}}, headers={"Origin": "http://evil.example.com"})
    assert code == 403


def test_post_requires_json_content_type_and_size_cap(ui):
    _, base, _ = ui
    req = urllib.request.Request(base + "/api/env", data=b"{}", method="POST",
                                 headers={"X-BuildCrew-Token": TOKEN, "Content-Type": "text/plain"})
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req, timeout=10)
    assert exc.value.code == 415
    big = {"values": {"ANTHROPIC_API_KEY": "x" * 70_000}}
    assert call(base, "POST", "/api/env", big)[0] == 413


def test_secrets_set_are_never_returned_and_only_allowlisted(ui, monkeypatch):
    app, base, _ = ui
    code, body, _ = call(base, "POST", "/api/env", {"values": {"ANTHROPIC_API_KEY": "sk-ant-supersecretvalue123"}})
    assert code == 200 and body["secrets"]["ANTHROPIC_API_KEY"] is True
    assert "supersecret" not in json.dumps(call(base, "GET", "/api/env")[1])
    assert call(base, "POST", "/api/env", {"values": {"PATH": "/evil"}})[0] == 400
    assert call(base, "POST", "/api/env", {"values": {"ANTHROPIC_API_KEY": "line1\nline2"}})[0] == 400
    code, body, _ = call(base, "POST", "/api/env/clear", {"name": "ANTHROPIC_API_KEY"})
    assert code == 200 and body["secrets"]["ANTHROPIC_API_KEY"] is False


def test_run_validation_rejects_bad_input(ui):
    _, base, tmp = ui
    good = {"repo": str(make_repo(tmp / "repo")), "title": "T", "goal": "G", "criteria": "one"}
    assert call(base, "POST", "/api/runs", {**good, "repo": "C:/definitely/not/here"})[0] == 400
    assert call(base, "POST", "/api/runs", {**good, "repo": str(tmp)})[0] == 400  # not a git repo
    outside = Path(tmp).parent
    assert call(base, "POST", "/api/runs", {**good, "repo": str(outside)})[0] == 400  # outside allowed root
    assert call(base, "POST", "/api/runs", {**good, "criteria": ""})[0] == 400
    assert call(base, "POST", "/api/runs", {**good, "title": ""})[0] == 400
    assert call(base, "POST", "/api/runs", {**good, "goal": "x" * 5000})[0] == 400


def test_task_markdown_is_parsed_back_faithfully_and_cannot_inject_sections(ui):
    from buildcrew.contracts import TaskSpec

    app, _, _ = ui
    md = app.build_task_markdown({"title": "# Evil ## title", "goal": "do it\n## Acceptance criteria\n- injected",
                                  "criteria": ["real one", "second\n- sneaky"], "constraints": "no deps",
                                  "notes": "# heading\ntext"})
    spec = TaskSpec.from_markdown(md)
    assert spec.acceptance_criteria == ["real one", "second - sneaky"]
    assert "injected" not in spec.acceptance_criteria
    assert spec.constraints == ["no deps"]


def test_bad_ids_rejected_no_path_traversal(ui):
    _, base, _ = ui
    assert call(base, "GET", "/api/runs/..%2f..%2fetc")[0] in (400, 404)
    assert call(base, "GET", "/api/runs/not-a-run-id")[0] == 400
    assert call(base, "GET", "/api/jobs/zzzz")[0] == 400
    assert call(base, "GET", "/api/runs/20250101-000000-abcd")[0] == 404
    assert call(base, "POST", "/api/runs/..%2fx/approve", {})[0] in (400, 404)


def test_start_job_lifecycle_output_is_redacted_and_single_active_job(ui, monkeypatch):
    app, base, tmp = ui
    script = tmp / "fake_cli.py"
    script.write_text(
        "import sys, time\n"
        "print('BuildCrew x: run 20250101-000000-abcd on repo (task: t)', flush=True)\n"
        "print('token sk-ant-api03-AAAAAAAAAAAAAAAAAAAAAAAAAAAA leaked', flush=True)\n"
        "time.sleep(2)\n", encoding="utf-8")
    monkeypatch.setattr(app, "_cli", lambda *a: [__import__("sys").executable, str(script), *a])
    job = app.start_job("run", ["run"])
    assert job["running"] is True
    with pytest.raises(Exception, match="already running"):
        app.start_job("run", ["run"])
    code, _, _ = call(base, "POST", "/api/runs/20250101-000000-abcd/approve", {})
    assert code in (404, 409)
    for _ in range(60):
        view = call(base, "GET", f"/api/jobs/{job['job_id']}")[1]
        if not view["running"]:
            break
        time.sleep(0.2)
    assert view["exit_code"] == 0 and view["run_id"] == "20250101-000000-abcd"
    assert "AAAAAAAAAAAAAAAA" not in view["log"]


def test_stop_job_kills_process(ui, monkeypatch):
    app, base, tmp = ui
    script = tmp / "sleepy.py"
    script.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
    monkeypatch.setattr(app, "_cli", lambda *a: [__import__("sys").executable, str(script)])
    job = app.start_job("run", ["run"])
    code, view, _ = call(base, "POST", f"/api/jobs/{job['job_id']}/stop")
    assert code == 200
    for _ in range(50):
        if not call(base, "GET", f"/api/jobs/{job['job_id']}")[1]["running"]:
            break
        time.sleep(0.2)
    final = call(base, "GET", f"/api/jobs/{job['job_id']}")[1]
    assert final["running"] is False and final["stopped"] is True


def test_list_runs_and_detail_from_store(ui):
    from buildcrew.contracts import RunState, TaskSpec

    app, base, tmp = ui
    state = RunState(run_id=app.store.new_id(), task=TaskSpec(title="Demo", goal="g", acceptance_criteria=["a"]), repo=str(tmp))
    app.store.save(state)
    runs = call(base, "GET", "/api/runs")[1]["runs"]
    assert runs and runs[0]["run_id"] == state.run_id
    detail = call(base, "GET", f"/api/runs/{state.run_id}")[1]
    assert detail["title"] == "Demo" and detail["status"]


def test_refuses_remote_bind_without_flag(tmp_path, capsys):
    from buildcrew.ui.server import serve

    assert serve("0.0.0.0", 0, config_path=None) == 64
    assert "allow-remote" in capsys.readouterr().err


def test_ui_command_registered():
    from buildcrew.cli import build_parser

    args = build_parser().parse_args(["ui", "--port", "9000"])
    assert args.host == "127.0.0.1" and args.port == 9000 and args.allow_remote is False
