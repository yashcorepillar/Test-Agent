from pathlib import Path

import pytest
import yaml

import buildcrew.agents.base as base
from buildcrew.agents.base import FakeAgentRunner
from buildcrew.cli import main
from buildcrew.contracts import RunStatus
from buildcrew.orchestrator.state import RunStore

from .helpers import dev_writes, make_repo, py_script, qa_writes

TASK = """# Add greeting

## Goal
Add a greeting module.

## Acceptance criteria
- greet() returns a greeting
- greet(name) includes the name
"""


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    monkeypatch.delenv("BUILDCREW_TRACE_ENDPOINT", raising=False)
    monkeypatch.delenv("BUILDCREW_TRACING_KEY", raising=False)
    monkeypatch.setattr("buildcrew.cli._load_env", lambda: None)  # tests must not read a developer's real .env
    cfg = yaml.safe_load((Path(__file__).parents[1] / "crew.yaml").read_text(encoding="utf-8"))
    cfg["runs_dir"] = str(tmp_path / "runs")
    cfg["security"].update({"llm": False, "online": False})
    cfg["gates"]["test_command"] = py_script(tmp_path, "ok.py", "import sys\nsys.exit(0)\n")
    cfg_path = tmp_path / "crew.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    task = tmp_path / "task.md"
    task.write_text(TASK, encoding="utf-8")
    runner = FakeAgentRunner({"dev": dev_writes("greeting.py", "def greet(n='world'):\n    return f'hi {n}'\n"),
                              "test": qa_writes()})
    monkeypatch.setattr(base, "SdkAgentRunner", lambda: runner)
    return {"cfg": cfg_path, "task": task, "repo": make_repo(tmp_path / "repo"), "runs": tmp_path / "runs"}


def run_id(runs: Path) -> str:
    return RunStore(runs).list()[0].run_id


def test_full_cli_flow_run_list_status_approve_cleanup(env: dict[str, Path], capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["run", "--repo", str(env["repo"]), "--task", str(env["task"]), "--config", str(env["cfg"])])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "AWAITING_APPROVAL" in out and "buildcrew approve" in out and "AgentHub" in out
    rid = run_id(env["runs"])

    assert main(["list", "--config", str(env["cfg"])]) == 0
    assert rid in capsys.readouterr().out
    assert main(["status", rid, "--config", str(env["cfg"])]) == 0
    status = capsys.readouterr().out
    assert "dev#1" in status and "gate security: PASS" in status

    assert main(["resume", rid, "--config", str(env["cfg"])]) == 64  # nothing to resume

    assert main(["approve", rid, "--config", str(env["cfg"]), "--note", "lgtm"]) == 0
    approve_out = capsys.readouterr().out
    assert "does not merge or push" in approve_out and f"crew/{rid}" in approve_out
    assert RunStore(env["runs"]).load(rid).status == RunStatus.APPROVED
    assert (env["runs"] / rid / "approval.json").is_file()
    assert main(["approve", rid, "--config", str(env["cfg"])]) == 64  # cannot approve twice

    wtree = Path(RunStore(env["runs"]).load(rid).worktree)
    assert wtree.exists()
    assert main(["cleanup", rid, "--config", str(env["cfg"])]) == 0
    assert not wtree.exists()


def test_blocked_run_shows_reason_and_can_be_rejected(
    env: dict[str, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from buildcrew.agents.base import AgentResult

    runner = FakeAgentRunner({"dev": lambda req: AgentResult(ok=False, error="boom"), "test": qa_writes()})
    monkeypatch.setattr(base, "SdkAgentRunner", lambda: runner)
    code = main(["run", "--repo", str(env["repo"]), "--task", str(env["task"]), "--config", str(env["cfg"])])
    out = capsys.readouterr().out
    assert code == 1 and "BLOCKED" in out and "resume" in out
    rid = run_id(env["runs"])
    assert main(["reject", rid, "--reason", "not needed", "--config", str(env["cfg"])]) == 0
    assert RunStore(env["runs"]).load(rid).status == RunStatus.REJECTED


def test_run_requires_git_repo(env: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    assert main(["run", "--repo", str(plain), "--task", str(env["task"]), "--config", str(env["cfg"])]) == 64


def test_missing_run_and_missing_task(env: dict[str, Path]) -> None:
    assert main(["status", "nope", "--config", str(env["cfg"])]) == 64
    assert main(["run", "--repo", str(env["repo"]), "--task", "missing.md", "--config", str(env["cfg"])]) == 64


def test_trace_check_requires_configuration(env: dict[str, Path], capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["trace-check", "--config", str(env["cfg"])]) == 64
    assert "BUILDCREW_TRACE_ENDPOINT" in capsys.readouterr().err


def test_doctor_reports_environment(env: dict[str, Path], capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["doctor", "--repo", str(env["repo"]), "--config", str(env["cfg"])])
    out = capsys.readouterr().out
    assert code == 0 and "claude-agent-sdk" in out and "secscout" in out and "BUILDCREW_TRACING_KEY" in out
    assert "set" in out and "tk_" not in out  # never prints key values


def test_scan_passthrough_to_secscout(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from secscout.testing_fixtures import build_clean_sample

    target = tmp_path / "clean"
    build_clean_sample(target)
    assert main(["scan", str(target), "--offline", "--out", str(tmp_path / "out")]) == 0
    assert (tmp_path / "out" / "security-report.json").is_file()
    assert "gate: PASSED" in capsys.readouterr().out


def test_env_file_loading_never_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from buildcrew.config import load_dotenv

    f = tmp_path / ".env"
    f.write_text("# c\nA_KEY=fromfile\nB_KEY='quoted'\nEMPTY=\n", encoding="utf-8")
    monkeypatch.setenv("A_KEY", "real")
    monkeypatch.delenv("B_KEY", raising=False)
    assert load_dotenv(f) == 1
    import os

    assert os.environ["A_KEY"] == "real" and os.environ["B_KEY"] == "quoted"
    monkeypatch.delenv("B_KEY")
