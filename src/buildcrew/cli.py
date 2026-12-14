"""buildcrew command line: run | resume | status | list | approve | reject | cleanup | doctor | trace-check | ui | scan."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import shutil
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

from buildcrew import __version__
from buildcrew.config import CrewConfig, load_config, load_dotenv
from buildcrew.contracts import RunState, RunStatus, TaskSpec, utcnow
from buildcrew.orchestrator.pipeline import Pipeline
from buildcrew.orchestrator.state import RunStore
from buildcrew.sandbox import worktree as wt
from buildcrew.tracing.otel import Tracing

EXIT_OK, EXIT_BLOCKED, EXIT_FAILED, EXIT_USAGE = 0, 1, 2, 64


def _load_env() -> None:
    for candidate in (Path.cwd() / ".env", Path(__file__).resolve().parents[2] / ".env"):
        load_dotenv(candidate)


def _cfg(args: argparse.Namespace) -> CrewConfig:
    cfg = load_config(getattr(args, "config", None))
    if getattr(args, "no_trace", False):
        cfg.tracing.enabled = False
    return cfg


def _drive(args: argparse.Namespace, state: RunState, cfg: CrewConfig, store: RunStore, resumed: bool) -> int:
    from buildcrew.agents.base import SdkAgentRunner

    tracing = Tracing(cfg.tracing, run_dir=store.dir(state.run_id))
    pipeline = Pipeline(cfg, store, SdkAgentRunner(), tracing)
    try:
        asyncio.run(pipeline.run(state, resumed=resumed))
        code = {RunStatus.AWAITING_APPROVAL: EXIT_OK, RunStatus.BLOCKED: EXIT_BLOCKED}.get(state.status, EXIT_FAILED)
    except Exception as exc:  # noqa: BLE001
        print(f"run failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        code = EXIT_FAILED
    finally:
        print(tracing.shutdown())
    print(f"\nRun {state.run_id}: {state.status.value}  cost ${state.total_cost_usd:.2f}")
    print(f"Summary : {store.dir(state.run_id) / 'RUN-SUMMARY.md'}")
    if state.trace_ids:
        print(f"Trace id: {state.trace_ids[-1]}  (AgentHub -> Traces, project BuildCrew)")
    if state.status == RunStatus.AWAITING_APPROVAL:
        print(f"Next    : review branch {state.branch}, then `buildcrew approve {state.run_id}`")
    elif state.status == RunStatus.BLOCKED:
        print(f"Reason  : {state.blocked_reason}")
        print(f"Next    : fix the cause, then `buildcrew resume {state.run_id} --reset-retries`")
    return code


def cmd_run(args: argparse.Namespace) -> int:
    cfg = _cfg(args)
    repo = Path(args.repo).resolve()
    if not wt.is_git_repo(repo):
        print(f"error: {repo} is not a git repository", file=sys.stderr)
        return EXIT_USAGE
    repo = Path(wt.git(repo, "rev-parse", "--show-toplevel").strip())  # always work from the repo root
    task = TaskSpec.from_file(args.task)
    store = RunStore(cfg.resolved_runs_dir())
    state = RunState(run_id=store.new_id(), task=task, repo=str(repo), base_ref=args.base_ref)
    store.save(state)
    print(f"BuildCrew {__version__}: run {state.run_id} on {repo.name} (task: {task.title})")
    return _drive(args, state, cfg, store, resumed=False)


def cmd_resume(args: argparse.Namespace) -> int:
    cfg = _cfg(args)
    store = RunStore(cfg.resolved_runs_dir())
    state = store.load(args.run_id)
    if state.status in (RunStatus.AWAITING_APPROVAL, RunStatus.APPROVED, RunStatus.REJECTED):
        print(f"run is {state.status.value}; nothing to resume", file=sys.stderr)
        return EXIT_USAGE
    if args.reset_retries:
        state.counters = type(state.counters)()
    state.blocked_reason = ""
    return _drive(args, state, cfg, store, resumed=True)


def cmd_status(args: argparse.Namespace) -> int:
    store = RunStore(_cfg(args).resolved_runs_dir())
    state = store.load(args.run_id)
    print(f"{state.run_id}: {state.status.value} (phase {state.phase}) cost ${state.total_cost_usd:.2f}")
    print(f"task: {state.task.title}\nbranch: {state.branch}\nworktree: {state.worktree}")
    for s in state.stages:
        print(f"  {s.stage}#{s.iteration}: {'ok' if s.ok else 'FAIL'} turns={s.turns} ${s.cost_usd:.2f} {s.error[:80]}")
    for g in state.gates[-6:]:
        print(f"  gate {g.name}: {'PASS' if g.passed else 'FAIL'}")
    if state.blocked_reason:
        print(f"blocked: {state.blocked_reason}")
    return EXIT_OK


def cmd_list(args: argparse.Namespace) -> int:
    for s in RunStore(_cfg(args).resolved_runs_dir()).list()[: args.limit]:
        print(f"{s.run_id}  {s.status.value:<18} ${s.total_cost_usd:>6.2f}  {s.task.title[:60]}")
    return EXIT_OK


def cmd_approve(args: argparse.Namespace) -> int:
    store = RunStore(_cfg(args).resolved_runs_dir())
    state = store.load(args.run_id)
    if state.status != RunStatus.AWAITING_APPROVAL:
        print(f"cannot approve: run is {state.status.value}", file=sys.stderr)
        return EXIT_USAGE
    state.status = RunStatus.APPROVED
    store.write_artifact(state.run_id, "approval.json", {"approved_by": getpass.getuser(), "at": utcnow(), "note": args.note})
    store.save(state)
    print(f"Approved {state.run_id}. BuildCrew does not merge or push. To adopt the change:")
    print(f'  git -C "{state.repo}" merge --no-ff {state.branch}      # or open a PR from {state.branch}')
    return EXIT_OK


def cmd_reject(args: argparse.Namespace) -> int:
    store = RunStore(_cfg(args).resolved_runs_dir())
    state = store.load(args.run_id)
    if state.status not in (RunStatus.AWAITING_APPROVAL, RunStatus.BLOCKED):
        print(f"cannot reject: run is {state.status.value}", file=sys.stderr)
        return EXIT_USAGE
    state.status, state.blocked_reason = RunStatus.REJECTED, args.reason
    store.write_artifact(state.run_id, "approval.json", {"rejected_by": getpass.getuser(), "at": utcnow(), "reason": args.reason})
    store.save(state)
    print(f"Rejected {state.run_id}.")
    return EXIT_OK


def cmd_cleanup(args: argparse.Namespace) -> int:
    store = RunStore(_cfg(args).resolved_runs_dir())
    state = store.load(args.run_id)
    if state.status == RunStatus.RUNNING:
        print("run is still RUNNING", file=sys.stderr)
        return EXIT_USAGE
    if state.worktree and Path(state.worktree).exists():
        wt.remove_worktree(Path(state.repo), Path(state.worktree))
        print(f"Removed worktree {state.worktree}. Branch {state.branch} is kept in {state.repo}.")
    return EXIT_OK


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg = _cfg(args)
    ok = True

    def line(label: str, good: bool, detail: str = "") -> None:
        nonlocal ok
        ok = ok and good
        print(f"[{'ok' if good else '!!'}] {label}{(': ' + detail) if detail else ''}")

    line("python", sys.version_info >= (3, 11), sys.version.split()[0])
    try:
        import claude_agent_sdk
        line("claude-agent-sdk", True, getattr(claude_agent_sdk, "__version__", "installed"))
    except ImportError:
        line("claude-agent-sdk", False, "pip install claude-agent-sdk")
    try:
        import secscout  # noqa: F401
        line("secscout", True)
    except ImportError:
        line("secscout", False, "pip install -e packages/secscout")
    line("git", bool(shutil.which("git")))
    line("runs dir", True, str(cfg.resolved_runs_dir()))
    for var in (cfg.tracing.endpoint_env, cfg.tracing.key_env):
        print(f"[{'ok' if os.environ.get(var) else '--'}] env {var}: {'set' if os.environ.get(var) else 'not set'}")
    for tool in ("gitleaks", "semgrep", "osv-scanner", "trivy", "npm", "pnpm", "python"):
        print(f"[{'ok' if shutil.which(tool) else '--'}] tool {tool}: {'found' if shutil.which(tool) else 'optional, not found'}")
    if args.repo:
        repo = Path(args.repo).resolve()
        line("target repo is git", wt.is_git_repo(repo), str(repo))
        if wt.is_git_repo(repo):
            from buildcrew.orchestrator import gates

            print("      (detected on your checkout; a run only sees COMMITTED files, e.g. an untracked lockfile is ignored)")
            print(f"      setup   : {gates.detect_setup_commands(repo) or 'none'}")
            print(f"      verify  : {gates.detect_verify_commands(repo) or 'none'}")
            print(f"      tests   : {gates.detect_test_command(repo) or 'none'}")
    if args.live:
        from buildcrew.smoke import run_smoke

        ok = run_smoke() and ok
    return EXIT_OK if ok else EXIT_FAILED


def cmd_trace_check(args: argparse.Namespace) -> int:
    """Send a small, realistic hand-made trace to AgentHub (no model calls, no cost)."""
    cfg = _cfg(args)
    cfg.tracing.enabled = True
    with tempfile.TemporaryDirectory() as tmp:
        tracing = Tracing(cfg.tracing, run_dir=Path(tmp))
        if not tracing.endpoint_configured:
            print(f"Set {cfg.tracing.endpoint_env} and {cfg.tracing.key_env} (see .env.example) first.", file=sys.stderr)
            tracing.shutdown()
            return EXIT_USAGE
        with tracing.span("crew.trace_check", "workflow", {"crew.run_id": "trace-check"}) as root:
            tid = f"{root.get_span_context().trace_id:032x}"
            with tracing.span("stage.dev", "agent", {"crew.stage": "dev", "gen_ai.agent.name": "dev-agent"}):
                with tracing.span("llm.call", "llm", {
                    "gen_ai.system": "anthropic", "gen_ai.request.model": "trace-check",
                    "gen_ai.usage.input_tokens": 10, "gen_ai.usage.output_tokens": 5,
                    "gen_ai.input.messages": '[{"role":"user","content":"hello from buildcrew trace-check"}]',
                    "gen_ai.output.messages": '[{"role":"assistant","content":"ok"}]',
                }):
                    pass
                with tracing.span("tool.Read", "tool", {"gen_ai.tool.name": "Read", "traceloop.entity.input": '{"file_path":"x"}',
                                                        "traceloop.entity.output": "ok"}):
                    pass
        print(f"trace id: {tid}")
        print(tracing.shutdown())
        print("Now open AgentHub -> Traces for your BuildCrew project;")
        print("a trace named 'crew.trace_check' should appear within about 10 seconds.")
    return EXIT_OK


def cmd_ui(args: argparse.Namespace) -> int:
    from buildcrew.ui.server import serve

    return serve(args.host, args.port, allow_remote=args.allow_remote, extra_hosts=args.allow_host,
                 allowed_root=args.allowed_root, config_path=args.config, open_browser=args.open)


def cmd_scan(args: argparse.Namespace) -> int:
    from secscout.cli import main as scout_main

    return int(scout_main(["scan", *args.rest]) or 0)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="buildcrew", description="Dev -> Test -> Security multi-agent workflow")
    p.add_argument("--version", action="version", version=f"buildcrew {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    def add(name: str, fn: Callable[[argparse.Namespace], int], help_text: str = "", config: bool = True):
        sp = sub.add_parser(name, help=help_text)
        if config:
            sp.add_argument("--config", help="path to crew.yaml")
        sp.set_defaults(fn=fn)
        return sp

    r = add("run", cmd_run, "start a run")
    r.add_argument("--repo", required=True)
    r.add_argument("--task", required=True, help="task spec (.md or .yaml)")
    r.add_argument("--base-ref", default="HEAD")
    r.add_argument("--no-trace", action="store_true")

    rs = add("resume", cmd_resume, "continue an interrupted or blocked run")
    rs.add_argument("run_id")
    rs.add_argument("--reset-retries", action="store_true")
    rs.add_argument("--no-trace", action="store_true")

    add("status", cmd_status).add_argument("run_id")
    add("list", cmd_list).add_argument("--limit", type=int, default=20)
    ap = add("approve", cmd_approve, "record human approval (never merges)")
    ap.add_argument("run_id")
    ap.add_argument("--note", default="")
    rj = add("reject", cmd_reject)
    rj.add_argument("run_id")
    rj.add_argument("--reason", required=True)
    add("cleanup", cmd_cleanup, "remove the run's worktree (branch is kept)").add_argument("run_id")
    dr = add("doctor", cmd_doctor, "check the environment")
    dr.add_argument("--repo")
    dr.add_argument("--live", action="store_true", help="also run one tiny real SDK call (max $0.10)")
    add("trace-check", cmd_trace_check, "send a hand-made trace to AgentHub")
    ui = add("ui", cmd_ui, "start the local web UI (loopback by default)")
    ui.add_argument("--host", default="127.0.0.1")
    ui.add_argument("--port", type=int, default=8765)
    ui.add_argument("--open", action="store_true", help="open the page in your browser")
    ui.add_argument("--allow-remote", action="store_true", help="allow a non-loopback bind (no TLS: use behind HTTPS + auth)")
    ui.add_argument("--allow-host", action="append", default=[], help="extra Host name accepted (repeatable)")
    ui.add_argument("--allowed-root", help="only allow repos under this folder")
    add("scan", cmd_scan, "run the security agent alone (secscout)", config=False).add_argument(
        "rest", nargs=argparse.REMAINDER)
    return p


def main(argv: list[str] | None = None) -> int:
    _load_env()
    args = build_parser().parse_args(argv)
    try:
        return int(args.fn(args))
    except (FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    raise SystemExit(main())
