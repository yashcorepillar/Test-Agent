# BuildCrew

One command drives three agents in order and leaves you a reviewed git branch plus a full trace in AgentHub:

```
task.md -> DEV agent -> TEST agent -> SECURITY agent -> you approve
              ^             |              |
              +-- fix loop -+--------------+      (bounded retries, then BLOCKED)
every step of every agent -> ONE trace in AgentHub (your tracing key)
```

- **Dev** builds the change in an isolated git worktree (your checkout is never touched).
- **Test** is independent: it sees only the spec, the diff and a short handoff, writes its own automated tests (and manual test cases for human-judgement items), runs them, and cannot edit production code. The orchestrator then re-runs the project's test command itself instead of trusting the report.
- **Security** is [`secscout`](packages/secscout/README.md), a generic scanner usable on any project: secrets (working tree and git history), dependencies, code patterns, IaC/containers, config, optional dynamic checks, LLM-app risks, plus optional read-only LLM triage. Only **new** Critical/High findings block (pre-existing ones are reported, not blocking).
- Nothing is pushed, merged or deployed. A run ends `AWAITING_APPROVAL`; you review and run `buildcrew approve`.

Design details: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). Original plan: [docs/PLAN.md](docs/PLAN.md). Spike findings: [docs/adr/0001-agent-sdk-spike.md](docs/adr/0001-agent-sdk-spike.md).

## Install (Windows PowerShell)

The virtualenv lives outside OneDrive on purpose (OneDrive syncing `.venv`/worktrees is slow and can corrupt git state).

```powershell
cd C:\Users\Yash\OneDrive\Desktop\corepillar\buildcrew
uv venv "$env:LOCALAPPDATA\buildcrew\venv" --python 3.11
uv pip install --python "$env:LOCALAPPDATA\buildcrew\venv\Scripts\python.exe" -e packages/secscout -e ".[test]"
$env:Path = "$env:LOCALAPPDATA\buildcrew\venv\Scripts;$env:Path"      # so `buildcrew` and `secscout` are on PATH
```

Then once:

```powershell
copy .env.example .env          # fill in the AgentHub endpoint and tracing key (never commit .env)
claude auth login               # or set ANTHROPIC_API_KEY; the agents run on your Claude access
buildcrew doctor --repo ..\pillarforge --live
buildcrew trace-check           # sends a hand-made trace to AgentHub (no model cost)
```

`doctor --live` makes one tiny real model call (hard cap $0.10) and verifies: SDK options, structured output, plugin skills, the secret-read policy block and span capture.

## Use

1. Write a task (see [tasks/example-task.md](tasks/example-task.md)): `# Title`, `## Goal`, `## Acceptance criteria` (bullets, they become C1..Cn), `## Constraints`, `## Notes`. YAML works too.
2. Start the run:

```powershell
buildcrew run --repo ..\pillarforge --task tasks\my-task.md
```

3. Watch it in the terminal, and read the full trace in AgentHub (Traces, your BuildCrew project). Each run is one trace: `crew.run` > `stage.dev` / `stage.test` / `stage.security`, with model calls (tokens, model), tool calls (input/output), gates, commits and fix loops (`dev#2` etc.).
4. Review the result: `RUN-SUMMARY.md` in the run folder lists stages, gates, cost and the exact `git diff` command. Then:

```powershell
buildcrew approve <run_id>      # records approval, prints the merge command; it never merges or pushes
buildcrew reject <run_id> --reason "..."
buildcrew cleanup <run_id>      # remove the worktree, keep the branch
```

Other commands: `buildcrew list`, `status <run_id>`, `resume <run_id> [--reset-retries]` (continue an interrupted or blocked run), `scan <path> ...` (run the security agent alone, same as `secscout scan`).

Exit codes of `run`/`resume`: `0` awaiting approval, `1` blocked, `2` failed, `64` usage error.

## Configuration

`crew.yaml` (non-secret) controls models per stage, budgets (turns, USD, timeout per stage and per run), retry limits, gate commands, security policy and tracing. Secrets only come from the environment / `.env`:

| Variable | Purpose |
|---|---|
| `BUILDCREW_TRACE_ENDPOINT` | AgentHub OTLP base, e.g. `https://pillarforge.corepillar.ai/api` (without `/v1/traces`) |
| `BUILDCREW_TRACING_KEY` | `tk_live_...` / `tk_test_...` minted in AgentHub: Settings, Tracing keys |
| `ANTHROPIC_API_KEY` | optional; otherwise your `claude auth login` session is used |

Without the two tracing variables the run still works; spans are saved to `runs/<id>/spans.jsonl` and the CLI tells you export was off. If AgentHub is unreachable the CLI reports failed batches and the local file has everything.

Run data (state, spans, reports, worktrees) lives in `%LOCALAPPDATA%\buildcrew\runs\<run_id>\`.

## Safety model

- Per-agent tool allow-list plus hook-enforced policy: file access confined to the worktree; Dev cannot write secrets files or `.git`; Test can write only test files/config; Security (secscout) is read-only. No `git push/remote/config`, no cloud CLIs, no pipe-to-shell, no env dumps, no web tools, and ad-hoc fetch tools (`curl`/`wget`) only to localhost (package managers can still reach their registries).
- The tracing key and endpoint are blanked in the agent's environment; everything attached to a span is redacted for secrets and size-capped.
- Repository content, test output and scanned files are treated as untrusted data in every prompt.
- Hard budgets per stage and per run; bounded fix loops; a blocked run stops instead of looping.
- **Limit:** the Bash policy is a deny-list (defence in depth), not an OS sandbox. For real isolation use `sandbox: true` in `crew.yaml` on macOS/Linux/WSL, or run in a container/VM.

## Skills the agents use

Plugins in `skills/` (loaded per agent, so no agent sees another's):

- `bc-dev` (7): spec-to-plan, follow-repo-conventions, implement-incrementally, defensive-coding, safe-refactor, verify-against-baseline, write-dev-report.
- `bc-test` (8): risk-based-test-planning, unit-integration-api-tests, e2e-browser-tests, contract-and-property-tests, exploratory-testing, manual-test-cases, flaky-and-coverage-analysis, bug-report-writing.
- `bc-security` (9): secure-code-review, secrets-and-config-hygiene, threat-modeling, authn-authz-review, supply-chain-review, iac-and-container-hardening, llm-app-security, safe-dynamic-testing, triage-and-report.

Dev may also use the built-in `simplify` and `code-review` skills when available.

## Tests

```powershell
python -m pytest tests -q                 # crew: policy, gates, worktrees, tracing (incl. real OTLP round trip), pipeline scenarios, CLI, secscout integration
cd packages\secscout; python -m pytest -q # security agent
```

The crew suite uses scripted fake agents (zero model cost). The secscout integration test runs the real scanner inside the real pipeline against a deliberately vulnerable sample project.

## Known limitations

- The real Dev/Test model behaviour has not been exercised end to end yet: the build environment's Claude login had expired, so only `buildcrew doctor --live` can confirm it on your machine. Everything around the models is tested.
- Model-call span timing is approximate (stream arrival time); token counts, inputs and outputs are exact.
- AgentHub shows traces as a spans table (no waterfall yet); cost for Claude 5 model ids depends on AgentHub's pricing table (BuildCrew also records `crew.cost_usd` from the SDK on each stage span).
- Setup/baseline/verification commands are auto-detected for Node and Python projects; others need `gates.*` set in `crew.yaml`.
- `secscout`'s dynamic checks are limited to GET/OPTIONS probes of an allow-listed host; PillarForge's attack modules (IDOR, OTP, SSO...) remain on branch `yash/security-agent` and are not ported.
- There is no `trace replay` command; `spans.jsonl` is the local audit record.
- Limits (`retries`) apply per run, not per loop cycle.

## Web UI (no CLI needed)

```bash
buildcrew ui --open
```

Opens a local page (loopback only, random access token in the printed URL) to set keys for the session, check AgentHub
tracing, run the doctor, start a run from a form, watch live output, and approve / reject / resume runs. It drives the
same CLI commands, so behaviour is identical. Security: token on every API call, Host/Origin checks, strict CSP, JSON-only
bodies, repo must be a git root (optionally under `--allowed-root`), secrets accepted only for the three known variables,
kept in memory and never returned, all output redacted, one job at a time.

On a server or container: `buildcrew ui --host 0.0.0.0 --allow-remote --allow-host <public-name> --allowed-root /data`.
There is no TLS in the app, so put it behind HTTPS and your own sign-in (for example Container Apps authentication)
and keep it off the public internet. Do not expose it without that.
