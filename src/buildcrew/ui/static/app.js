"use strict";
// All dynamic text is written with textContent only (no HTML parsing), so run output cannot inject markup.

const $ = (id) => document.getElementById(id);
let token = "";
let currentJob = null;
let currentRun = null;
let pollTimer = null;

function loadToken() {
  const m = /[#&]token=([^&]+)/.exec(location.hash);
  if (m) {
    token = decodeURIComponent(m[1]);
    try { sessionStorage.setItem("bc-token", token); } catch (_) { /* storage may be blocked */ }
    history.replaceState(null, "", location.pathname); // keep the token out of the address bar and history
  } else {
    try { token = sessionStorage.getItem("bc-token") || ""; } catch (_) { token = ""; }
  }
}

function banner(msg) {
  const b = $("banner");
  b.textContent = msg || "";
  b.hidden = !msg;
  if (msg) b.scrollIntoView({ block: "center", behavior: "smooth" });
}

async function api(method, path, body) {
  const opts = { method, headers: { "X-BuildCrew-Token": token } };
  if (method === "POST") {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body || {});
  }
  let res;
  try { res = await fetch(path, opts); } catch (_) { throw new Error("Cannot reach the BuildCrew server. Is it still running?"); }
  let data = {};
  try { data = await res.json(); } catch (_) { /* empty */ }
  if (res.status === 401) throw new Error("Not authorised. Open the full URL printed by `buildcrew ui` (it contains the token).");
  if (!res.ok) throw new Error(data.error || `Request failed (${res.status})`);
  return data;
}

function el(tag, text, cls) {
  const e = document.createElement(tag);
  if (text !== undefined) e.textContent = text;
  if (cls) e.className = cls;
  return e;
}

function busy(button, on, label) {
  if (!button) return;
  if (on) { button.dataset.label = button.textContent; button.textContent = label || "Working..."; }
  else if (button.dataset.label) { button.textContent = button.dataset.label; }
  button.disabled = on;
}

async function guarded(button, label, fn) {
  banner("");
  busy(button, true, label);
  try { return await fn(); } catch (e) { banner(e.message); } finally { busy(button, false); }
}

function showOutput(id, text) {
  const o = $(id);
  o.textContent = text || "";
  o.hidden = !text;
}

/* ---- setup ---- */
async function refreshEnv() {
  const env = await api("GET", "/api/env");
  $("version").textContent = `v${env.version}`;
  const checks = $("checks");
  checks.replaceChildren();
  const add = (label, ok) => checks.append(Object.assign(el("li", `${ok ? "OK" : "Missing"}: ${label}`, `pill ${ok ? "ok" : "bad"}`)));
  add("git", env.checks.git);
  add("Claude Agent SDK", env.checks.claude_agent_sdk);
  add("secscout", env.checks.secscout);
  for (const [name, set] of Object.entries(env.secrets)) add(name, set);

  const fields = $("secret-fields");
  if (!fields.dataset.built) {
    fields.dataset.built = "1";
    for (const name of Object.keys(env.secrets)) {
      const label = el("label", name);
      const input = document.createElement("input");
      input.type = name === env.tracing_endpoint_var ? "text" : "password";
      input.name = name;
      input.autocomplete = "off";
      input.spellcheck = false;
      input.placeholder = name === env.tracing_endpoint_var ? "https://devpfg.corepillar.ai/api" : "paste, then Save";
      label.append(input);
      fields.append(label);
    }
  }
  for (const input of fields.querySelectorAll("input")) {
    if (env.secrets[input.name]) input.placeholder = "set (enter a new value to replace)";
  }
}

$("secrets-form").addEventListener("submit", (ev) => {
  ev.preventDefault();
  const values = {};
  for (const i of $("secret-fields").querySelectorAll("input")) if (i.value.trim()) values[i.name] = i.value.trim();
  if (!Object.keys(values).length) { banner("Enter at least one value."); return; }
  guarded(ev.submitter, "Saving...", async () => {
    await api("POST", "/api/env", { values });
    for (const i of $("secret-fields").querySelectorAll("input")) i.value = "";
    await refreshEnv();
    showOutput("setup-output", "Saved for this session.");
  });
});

$("btn-trace").addEventListener("click", (ev) => guarded(ev.currentTarget, "Checking...", async () => {
  const r = await api("POST", "/api/trace-check");
  showOutput("setup-output", r.output || "(no output)");
}));

$("btn-doctor").addEventListener("click", (ev) => guarded(ev.currentTarget, "Running...", async () => {
  const r = await api("POST", "/api/doctor", { repo: $("doctor-repo").value.trim(), live: $("doctor-live").checked });
  showOutput("setup-output", r.output || "(no output)");
}));

/* ---- run ---- */
$("btn-fill").addEventListener("click", () => {
  $("title").value = "Add a health endpoint";
  $("goal").value = "Expose a lightweight health-check route so operators and uptime monitors can verify the service is running.";
  $("criteria").value = 'GET /api/health returns HTTP 200 with JSON {"status":"ok"}\n' +
    "The route requires no authentication and reveals no secrets, versions or configuration\nNon-GET methods return 405";
  $("constraints").value = "Follow the existing API route conventions and response envelope in this repository\nDo not add dependencies";
});

$("run-form").addEventListener("submit", (ev) => {
  ev.preventDefault();
  guarded($("btn-start"), "Starting...", async () => {
    const job = await api("POST", "/api/runs", {
      repo: $("repo").value.trim(), title: $("title").value, goal: $("goal").value,
      criteria: $("criteria").value, constraints: $("constraints").value, notes: $("notes").value,
    });
    trackJob(job.job_id);
  });
});

$("btn-stop").addEventListener("click", (ev) => guarded(ev.currentTarget, "Stopping...", async () => {
  if (currentJob) await api("POST", `/api/jobs/${currentJob}/stop`);
}));

function trackJob(jobId) {
  currentJob = jobId;
  clearTimeout(pollTimer);
  pollJob();
}

async function pollJob() {
  if (!currentJob) return;
  try {
    const j = await api("GET", `/api/jobs/${currentJob}`);
    const status = $("job-status");
    status.textContent = j.running ? `Running... ${j.elapsed_s}s` :
      (j.stopped ? "Stopped." : j.exit_code === 0 ? "Finished. Review the run below." :
        j.exit_code === 1 ? "Finished: blocked. See the run below." : `Finished with exit code ${j.exit_code}.`);
    showOutput("job-log", j.log);
    $("job-log").scrollTop = $("job-log").scrollHeight;
    $("btn-stop").hidden = !j.running;
    $("btn-start").disabled = j.running;
    if (j.run_id) currentRun = currentRun || j.run_id;
    if (j.running) { pollTimer = setTimeout(pollJob, 2500); }
    else { currentJob = null; await refreshRuns(); if (j.run_id) openRun(j.run_id); }
  } catch (e) { banner(e.message); pollTimer = setTimeout(pollJob, 5000); }
}

/* ---- runs ---- */
async function refreshRuns() {
  const data = await api("GET", "/api/runs");
  const body = $("runs-body");
  body.replaceChildren();
  $("runs-empty").hidden = data.runs.length > 0;
  for (const r of data.runs) {
    const tr = document.createElement("tr");
    tr.tabIndex = 0;
    tr.setAttribute("role", "button");
    tr.setAttribute("aria-label", `Open run ${r.run_id}`);
    for (const t of [r.run_id, r.status, `$${r.cost_usd.toFixed(2)}`, r.title]) tr.append(el("td", t));
    const open = () => openRun(r.run_id);
    tr.addEventListener("click", open);
    tr.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); open(); } });
    body.append(tr);
  }
  if (data.active_job && !currentJob) trackJob(data.active_job);
}

async function openRun(runId) {
  try {
    const d = await api("GET", `/api/runs/${runId}`);
    currentRun = runId;
    $("detail").hidden = false;
    $("detail-title").textContent = `${d.title} (${d.status})`;
    $("detail-meta").textContent = `Run ${d.run_id} | phase ${d.phase} | cost $${d.cost_usd.toFixed(2)} | branch ${d.branch || "-"} | repo ${d.repo}`;
    const stages = $("detail-stages");
    stages.replaceChildren();
    for (const s of d.stages) {
      stages.append(el("li", `${s.ok ? "OK  " : "FAIL"} ${s.stage} #${s.iteration}  turns ${s.turns}  $${s.cost_usd.toFixed(2)} ${s.error}`));
    }
    if (!d.stages.length) stages.append(el("li", "none yet"));
    const gates = $("detail-gates");
    gates.replaceChildren();
    for (const g of d.gates) gates.append(el("li", `${g.passed ? "PASS" : "FAIL"} ${g.name}`));
    if (!d.gates.length) gates.append(el("li", "none yet"));
    const blocked = $("detail-blocked");
    blocked.textContent = d.blocked_reason ? `Blocked: ${d.blocked_reason}` : "";
    blocked.hidden = !d.blocked_reason;
    $("btn-approve").disabled = d.status !== "AWAITING_APPROVAL";
    $("btn-reject").disabled = !["AWAITING_APPROVAL", "BLOCKED"].includes(d.status);
    $("btn-resume").hidden = d.status !== "BLOCKED";
    $("detail-trace").textContent = d.trace_id ? `Trace id ${d.trace_id}: open AgentHub, Traces.` : "";
    $("detail").scrollIntoView({ block: "nearest" });
  } catch (e) { banner(e.message); }
}

$("btn-refresh").addEventListener("click", (ev) => guarded(ev.currentTarget, "Refreshing...", refreshRuns));

$("btn-approve").addEventListener("click", (ev) => guarded(ev.currentTarget, "Approving...", async () => {
  const r = await api("POST", `/api/runs/${currentRun}/approve`, { note: $("decision-note").value });
  await openRun(currentRun); await refreshRuns(); banner(""); showOutput("job-log", r.output);
}));

$("btn-reject").addEventListener("click", (ev) => guarded(ev.currentTarget, "Rejecting...", async () => {
  const reason = $("decision-note").value.trim();
  if (!reason) throw new Error("Enter a reason to reject.");
  await api("POST", `/api/runs/${currentRun}/reject`, { reason });
  await openRun(currentRun); await refreshRuns();
}));

$("btn-resume").addEventListener("click", (ev) => guarded(ev.currentTarget, "Resuming...", async () => {
  const job = await api("POST", `/api/runs/${currentRun}/resume`, { reset_retries: true });
  trackJob(job.job_id);
}));

/* ---- start ---- */
(async function init() {
  loadToken();
  if (!token) { banner("No access token. Open the full URL printed by `buildcrew ui` in your terminal."); return; }
  try { await refreshEnv(); await refreshRuns(); } catch (e) { banner(e.message); }
})();
