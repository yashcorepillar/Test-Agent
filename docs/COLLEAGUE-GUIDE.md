# Using BuildCrew on the Azure host

For a teammate who already has BuildCrew installed on an Azure Linux VM. Assumes the install from `README.md`
is done (a Python 3.11 venv with `pip install -e packages/secscout -e ".[test]"`). Adjust paths to your setup.

## One-time setup per session

1. Connect to the VM (SSH or Azure Bastion) and open a shell as the user that owns the install.
2. Activate the environment and go to the project:
   ```bash
   source ~/venv/bin/activate
   cd ~/buildcrew
   ```
3. Set secrets as environment variables for this session only (do not paste them in chat or commit them):
   ```bash
   read -rsp "Anthropic key: " ANTHROPIC_API_KEY; export ANTHROPIC_API_KEY; echo
   read -rsp "AgentHub tracing key (tk_test_...): " BUILDCREW_TRACING_KEY; export BUILDCREW_TRACING_KEY; echo
   export BUILDCREW_TRACE_ENDPOINT="https://devpfg.corepillar.ai/api"   # base URL, no /v1/traces
   ```
   Use the tracing key of the AgentHub project where the traces should appear.

## Check it works

```bash
buildcrew doctor --repo ~/work/target-repo --live    # one real model call, max $0.10
buildcrew trace-check                                 # sends one test span to AgentHub
```
Then open AgentHub, Traces, and look for `crew.trace_check`.

## Run the agent on a repo

Use a throwaway clone, never a repo with uncommitted work or production credentials. The run only reads
committed files, works in its own git worktree, and never pushes.

```bash
git clone <repo-url> ~/work/target-repo
buildcrew run --repo ~/work/target-repo --task tasks/example-task.md
```

Write your own task as a markdown file (see `tasks/example-task.md`): goal, acceptance criteria, constraints.
The pipeline is Dev, then build check, then Test, then test check, then Security. Failures loop back to Dev a
bounded number of times, then the run stops as `BLOCKED`.

## Review and decide

```bash
buildcrew list
buildcrew status                 # state of the latest run
```
Open the run folder it prints: `summary.md` (what happened), the branch `crew/<run_id>` in the target repo
(the code), and the security report. When satisfied:
```bash
buildcrew approve                # marks it approved; BuildCrew still never pushes or merges
buildcrew reject
```
Merging is yours: review the `crew/<run_id>` branch and open a PR from it like any other change.

## Read the traces

AgentHub, project that owns the tracing key, Traces. One trace per run: stages, model calls (tokens, cost),
tool calls, gates and git steps, all under the same trace.

## Security scan on any project (standalone)

```bash
buildcrew scan --help            # passes through to secscout
```
Dynamic probes only hit localhost unless the target owner approves other hosts. Never aim it at a shared or
production URL without written approval.

## Cost and safety

- Each run is capped by `run_max_usd` in `crew.yaml`. Keep it small at first.
- Stop the VM when finished (Azure portal or `az vm deallocate`) to stop compute charges.
- Rotate the Anthropic and tracing keys if they were ever pasted anywhere shared.
- Known limits: the Bash policy is a deny-list, not an OS sandbox. Use a disposable VM or `sandbox: true` in
  `crew.yaml` (Linux/WSL/macOS). Keep the VM free of production secrets.

## If something fails

- `doctor` auth error: check `ANTHROPIC_API_KEY` is exported in this shell.
- `trace-check` 401: wrong or revoked tracing key. 404: wrong endpoint (should end at `/api`).
- Run `BLOCKED`: read `summary.md` for the gate that failed and the last feedback given to Dev.

## Prefer a page over the command line?

Start the web UI instead of typing commands: `buildcrew ui --open` (see README, "Web UI"). On the Azure container,
run it with `--host 0.0.0.0 --allow-remote --allow-host <your-app-hostname> --allowed-root /data` and reach it
through an HTTPS, signed-in route only. The access token is printed in the container log on start.
