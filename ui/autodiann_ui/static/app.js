// autodiann-ui front end: plain JS, no build step. Talks only to the local
// server's /api; the server does all SSH work.
"use strict";

// ---------------------------------------------------------------------------
// Utilities
// ---------------------------------------------------------------------------

const $ = (sel, el = document) => el.querySelector(sel);

// h("div", {class: "x", onclick: fn}, child, [children], "text")
function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else if (k === "value") el.value = v;
    else if (k === "checked") el.checked = !!v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  const add = (c) => {
    if (c === null || c === undefined || c === false) return;
    if (Array.isArray(c)) c.forEach(add);
    else el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  };
  children.forEach(add);
  return el;
}

// el.replaceChildren(...) skipping null/false children, as h() does (the DOM
// method would insert them as the text "null").
function put(el, ...kids) {
  el.replaceChildren(...kids.flat().filter((k) => k !== null && k !== undefined && k !== false));
}

function fmtBytes(n) {
  if (n === null || n === undefined || n < 0) return "";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(i && n < 10 ? 1 : 0)} ${u[i]}`;
}

function toDate(t) {
  if (!t) return null;
  if (typeof t === "number") return new Date(t * 1000);
  // status.json uses +hhmm offsets; Date wants +hh:mm.
  const d = new Date(String(t).replace(/([+-]\d\d)(\d\d)$/, "$1:$2"));
  return isNaN(d) ? null : d;
}

function fmtAgo(t) {
  const d = toDate(t);
  if (!d) return "";
  const s = Math.round((Date.now() - d) / 1000);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return `${Math.floor(s / 86400)} d ago`;
}

function fmtTime(t) {
  const d = toDate(t);
  return d ? d.toLocaleString([], { dateStyle: "medium", timeStyle: "short" }) : "";
}

function toast(msg, kind = "") {
  const t = h("div", { class: `toast ${kind}` }, msg);
  $("#toasts").append(t);
  setTimeout(() => t.remove(), kind === "bad" ? 9000 : 4500);
}

// ---------------------------------------------------------------------------
// API
// ---------------------------------------------------------------------------

const S = {
  token: "", state: null, conn: { status: "unknown" }, schema: null,
  timers: [], renderId: 0,
};

(function readToken() {
  const m = location.hash.match(/token=([^&]+)/);
  try {
    if (m) {
      localStorage.setItem("autodiann-ui-token", m[1]);
      history.replaceState(null, "", location.pathname + "#/");
    }
    S.token = localStorage.getItem("autodiann-ui-token") || "";
  } catch (e) {
    S.token = m ? m[1] : "";
  }
})();

async function api(method, path, body) {
  const r = await fetch(path, {
    method,
    headers: { "X-Token": S.token, "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  let data = {};
  try { data = await r.json(); } catch (e) { /* empty body */ }
  if (!r.ok) {
    const err = new Error(data.error || `${r.status} ${r.statusText}`);
    err.code = data.code;
    err.status = r.status;
    if (data.code === "not_connected") pollConn();
    throw err;
  }
  return data;
}

// Run fn, reporting failures as a toast; returns undefined on failure.
async function attempt(fn, what) {
  try {
    return await fn();
  } catch (e) {
    if (e.code !== "not_connected") toast(`${what ? what + ": " : ""}${e.message}`, "bad");
    return undefined;
  }
}

function every(ms, fn) {
  const id = setInterval(fn, ms);
  S.timers.push(id);
  return id;
}

// ---------------------------------------------------------------------------
// Connection pill + profile selector
// ---------------------------------------------------------------------------

async function pollConn() {
  let c;
  try { c = await api("GET", "/api/connection"); }
  catch (e) {
    if (e.code === "bad_token") showTokenHelp();
    return;
  }
  const was = S.conn.status;
  S.conn = c;
  const pill = $("#conn");
  pill.className = `conn ${c.status}`;
  $(".label", pill).textContent = {
    connected: c.target, connecting: "Logging in…", disconnected: "Disconnected",
    no_profile: "No cluster set up",
  }[c.status] || c.status;
  pill.title = c.status === "disconnected" ? "Click to connect" : c.target || "";

  const banner = $("#banner");
  banner.replaceChildren();
  if (c.status === "connecting") {
    banner.append(h("div", { class: "callout warn" },
      h("b", {}, "Logging in to ", c.target, ". "),
      "Complete the password / two-factor prompt in the terminal where autodiann-ui is running."));
  } else if (c.status === "disconnected") {
    banner.append(h("div", { class: "callout bad" },
      h("div", { class: "row between" },
        h("span", {}, h("b", {}, "Not connected to ", c.target, ". "),
          "Your jobs keep running on the cluster; reconnect to monitor them."),
        h("button", { class: "primary small", onclick: connect }, "Connect")),
      c.message ? h("div", { class: "small", style: "margin-top:6px" }, c.message) : null));
  }
  if (was !== "connected" && c.status === "connected" && was !== "unknown") render();
}

async function connect() {
  const c = await attempt(() => api("POST", "/api/connect"), "Connect");
  if (c) pollConn();
}

function showTokenHelp() {
  $("#view").replaceChildren(h("div", { class: "panel empty" },
    h("h2", {}, "Open autodiann-ui from its link"),
    h("p", {}, "This page needs the link printed in the terminal when autodiann-ui started ",
      "(it contains an access key). Copy it from the terminal and open it here.")));
}

async function loadState() {
  S.state = await api("GET", "/api/state");
  const sel = $("#profile");
  sel.replaceChildren(...S.state.profiles.map((p) =>
    h("option", { value: p.name }, p.name)));
  sel.value = S.state.active;
  sel.hidden = S.state.profiles.length < 2;
}

$("#profile").addEventListener("change", async (e) => {
  await attempt(() => api("POST", "/api/active", { name: e.target.value }));
  S.schema = null;
  await loadState();
  await pollConn();
  location.hash = "#/";
  render();
});
$("#conn").addEventListener("click", () => {
  if (S.conn.status === "disconnected") connect();
  else if (S.conn.status === "no_profile") location.hash = "#/settings";
});

async function getSchema() {
  if (!S.schema) S.schema = await api("GET", "/api/schema");
  return S.schema;
}

// ---------------------------------------------------------------------------
// Router
// ---------------------------------------------------------------------------

const ROUTES = [
  [/^#?\/?$/, viewRuns, "runs"],
  [/^#\/new$/, (rid) => viewEditor({}, rid), "runs"],
  [/^#\/run\/([0-9a-f]+)$/, viewRun, "runs"],
  [/^#\/run\/([0-9a-f]+)\/edit$/, (id, rid) => viewEditor({ runId: id }, rid), "runs"],
  [/^#\/analysis$/, viewAnalyses, "analysis"],
  [/^#\/analysis\/new(?:\?run=([0-9a-f]+))?$/, (runId, rid) => viewPioWorkspace({ runId }, rid), "analysis"],
  [/^#\/analysis\/([0-9a-f]+)(?:\/edit)?$/, (id, rid) => viewPioWorkspace({ analysisId: id }, rid), "analysis"],
  [/^#\/inspect$/, viewInspectList, "inspect"],
  [/^#\/inspect\/([0-9a-f]+)$/, viewInspect, "inspect"],
  [/^#\/settings$/, viewSettings, "settings"],
];

function render() {
  S.timers.forEach(clearInterval);
  S.timers = [];
  const id = ++S.renderId;
  for (const [rx, fn, nav] of ROUTES) {
    const m = location.hash.match(rx);
    if (m) {
      document.querySelectorAll("[data-nav]").forEach((a) =>
        a.classList.toggle("active", a.dataset.nav === nav));
      if (!S.state.profiles.length && nav !== "settings") {
        location.hash = "#/settings";
        return;
      }
      fn(...m.slice(1), id);
      return;
    }
  }
  location.hash = "#/";
}

// True if the view that started a request is still the one on screen.
const current = (id) => id === S.renderId;

window.addEventListener("hashchange", render);

// ---------------------------------------------------------------------------
// Shared bits for runs
// ---------------------------------------------------------------------------

const STATE_LABEL = {
  "running": "Running", "queued": "Queued", "done": "Done", "failed": "Failed",
  "terminated": "Stopped", "lost": "Lost", "stopped": "Stopped",
  "not submitted": "Not submitted", "waiting": "Waiting for run",
};

function badge(state) {
  return h("span", { class: `badge ${state || ""}` }, STATE_LABEL[state] || state || "Unknown");
}

const STAGES = [
  ["Setup", ["INIT"]],
  ["Parameters", ["WAITING_FOR_PARAMS", "OPT_RUNNING"]],
  ["Library", ["WAITING_FOR_EMP", "EMP_RUNNING"]],
  ["Processing", ["PROCESSING"]],
  ["Final quant", ["FINAL"]],
  ["Done", ["DONE"]],
];

// The stages a run goes through: no library step with the in silico library
// (status files written before use_empirical existed keep every stage).
const stagesOf = (s) => STAGES.filter(([label]) => label !== "Library" || s.use_empirical !== false);

// {value, max, label} describing progress through the current phase.
function progressOf(s) {
  const f = (s && s.files) || {};
  const stable = f.stable ?? 0;
  switch (s && s.phase) {
    case "WAITING_FOR_PARAMS": case "OPT_RUNNING":
      return { value: Math.min(stable, f.param_opt_min || 0), max: f.param_opt_min,
        label: `${stable} / ${f.param_opt_min} files for parameter optimisation` };
    case "WAITING_FOR_EMP": case "EMP_RUNNING":
      return { value: Math.min(stable, f.emp_lib_min || 0), max: f.emp_lib_min,
        label: `${stable} / ${f.emp_lib_min} files for the library step` };
    case "PROCESSING": case "FINAL": case "DONE":
      return { value: f.processed ?? 0, max: f.expected,
        label: `${f.processed ?? 0} / ${f.expected} files processed` +
          (f.stable != null && f.stable > (f.processed ?? 0) ? ` (${f.stable} arrived)` : "") };
    default:
      return null;
  }
}

function progressBar(p) {
  if (!p || !p.max) return null;
  const pct = Math.max(0, Math.min(100, (100 * p.value) / p.max));
  return h("div", { class: "progress", title: p.label }, h("div", { style: `width:${pct}%` }));
}

// ---------------------------------------------------------------------------
// Runs list
// ---------------------------------------------------------------------------

async function viewRuns(rid) {
  const view = $("#view");
  const list = h("div", { class: "runs" });
  const profile = S.state.active;
  view.replaceChildren(
    h("div", { class: "page-head" },
      h("div", {}, h("h1", {}, "Runs"),
        h("div", { class: "sub muted" }, `On ${profile}. Jobs run on the cluster; closing this window doesn't stop them.`)),
      h("div", { class: "row" },
        h("button", { onclick: findJobs }, "Find running jobs"),
        h("button", { onclick: openExisting }, "Open existing config…"),
        h("button", { class: "primary", onclick: () => (location.hash = "#/new") }, "New run"))),
    list);

  const draw = (runs) => {
    if (!current(rid)) return;
    if (!runs.length) {
      list.replaceChildren(h("div", { class: "panel empty" },
        h("p", {}, "No runs yet."),
        h("p", {}, "Start a ", h("a", { href: "#/new" }, "new run"),
          ", open an existing autodiann.conf, or find jobs you started from the command line.")));
      return;
    }
    list.replaceChildren(...runs.map(runCard));
  };

  draw(await api("GET", "/api/runs"));
  if (!current(rid)) return;
  const refresh = async () => {
    if (S.conn.status !== "connected") return;
    try { draw(await api("POST", "/api/runs/refresh")); } catch (e) { /* shown by pill */ }
  };
  refresh();
  every(30000, refresh);
}

function runCard(r) {
  const s = r.summary || {};
  const p = progressOf(s);
  return h("div", { class: "panel run-card", onclick: () => (location.hash = `#/run/${r.id}`) },
    h("div", { class: "grow" },
      h("div", { class: "name ellipsis" }, r.name),
      h("div", { class: "muted small mono ellipsis", title: r.conf }, r.conf)),
    h("div", {}, badge(s.state)),
    h("div", { class: "grow stack" },
      h("div", { class: "small ellipsis" },
        s.step || (s.phase ? s.phase.replace(/_/g, " ").toLowerCase() : "—")),
      progressBar(p),
      p ? h("div", { class: "muted small" }, p.label) : null),
    h("div", { class: "muted small", style: "text-align:right" },
      s.job_id ? h("div", {}, `job ${s.job_id}`) : null,
      s.updated_at ? h("div", { title: fmtTime(s.updated_at) }, fmtAgo(s.updated_at)) : null));
}

async function openExisting() {
  const conf = await pickPath({ title: "Open an existing autodiann.conf", mode: "file" });
  if (!conf) return;
  const r = await attempt(() => api("POST", "/api/runs/import", { conf }), "Open");
  if (r) location.hash = `#/run/${r.id}`;
}

async function findJobs() {
  const body = h("div", {}, h("span", { class: "spinner" }), " Looking for autodiann jobs in the queue…");
  const m = modal("Running autodiann jobs", body, [h("button", { onclick: () => m.close() }, "Close")]);
  let found;
  try { found = await api("POST", "/api/runs/discover"); }
  catch (e) { body.replaceChildren(h("div", { class: "callout bad" }, e.message)); return; }
  if (!found.length) {
    body.replaceChildren(h("p", { class: "muted" }, "None of your jobs named autodiann are queued or running."));
    return;
  }
  body.replaceChildren(h("table", { class: "files" }, found.map((f) =>
    h("tr", {},
      h("td", {}, h("div", {}, `job ${f.job_id} `, h("span", { class: "muted" }, f.state.toLowerCase())),
        h("div", { class: "fname muted" }, f.conf || `${f.dir} (no autodiann.conf found)`)),
      h("td", { class: "act" }, f.known ? h("span", { class: "muted small" }, "Added")
        : f.conf ? h("button", {
          class: "small", onclick: async (e) => {
            e.target.disabled = true;
            const r = await attempt(() => api("POST", "/api/runs/import",
              { conf: f.conf, job_id: f.job_id }), "Add");
            if (r) { m.close(); location.hash = `#/run/${r.id}`; } else e.target.disabled = false;
          },
        }, "Add") : null)))));
}

// ---------------------------------------------------------------------------
// Run detail
// ---------------------------------------------------------------------------

async function viewRun(id, rid) {
  const view = $("#view");
  let run = await attempt(() => api("GET", `/api/runs/${id}?cached=1`));
  if (!run || !current(rid)) return;

  const head = h("div");
  const statusPanel = h("div", { class: "panel" });
  const log = logViewer((q) => `/api/runs/${id}/log?${q}`, rid);
  const resultsPanel = h("div", { class: "panel" });
  const dl = downloadsPanel({ run_id: id }, rid);
  view.replaceChildren(head, statusPanel, log.el, resultsPanel, dl.el);

  // -- status ---------------------------------------------------------------
  const drawStatus = () => {
    const s = run.summary || {};
    const active = s.active;
    const canFinal = active && ["WAITING_FOR_PARAMS", "WAITING_FOR_EMP", "PROCESSING"].includes(s.phase);
    head.replaceChildren(h("div", { class: "page-head" },
      h("div", { class: "grow" },
        h("div", { class: "row" }, h("h1", {}, run.name), badge(s.state)),
        h("div", { class: "sub muted small mono" }, run.conf),
        h("div", { class: "muted small mono" }, "Output: ", run.out_dir)),
      h("div", { class: "row" },
        h("button", { onclick: () => (location.hash = `#/run/${id}/edit`) }, "Edit config"),
        !active ? h("button", { onclick: resubmit }, s.state === "not submitted" ? "Submit" : "Resubmit") : null,
        canFinal ? h("button", { onclick: finalize, title: "Run final quantitation on the files processed so far (crossrun.sh)" }, "Finalize now") : null,
        active ? h("button", { class: "danger", onclick: cancel }, "Cancel job") : null,
        h("button", { class: "link small", onclick: forget, title: "Remove from this list (nothing is deleted on the cluster)" }, "Forget"))));

    const callouts = [];
    if (s.note) callouts.push(h("div", { class: "callout bad" }, s.note));
    if (s.error && ["failed", "terminated", "lost"].includes(s.state))
      callouts.push(h("div", { class: "callout bad" }, h("b", {}, "Error: "), s.error));
    if (s.last_warning && active)
      callouts.push(h("div", { class: "callout warn small" }, s.last_warning));
    if (s.state === "done")
      callouts.push(h("div", { class: "callout ok" }, "Finished. Results are in ",
        h("code", {}, `${run.out_dir}/final`), " (download below)."));
    if (run.auto_analysis || run.auto_inspect)
      callouts.push(h("div", { class: "callout small" }, s.state === "done" ? "Queued when the run finished: " : "When the run finishes, autodiann queues ",
        run.auto_analysis ? h("a", { href: `#/analysis/${run.auto_analysis}` }, "a proteomeio analysis") : null,
        run.auto_analysis && run.auto_inspect ? " and " : null,
        run.auto_inspect ? h("a", { href: `#/inspect/${id}` }, "the inspection index") : null, "."));

    const runStages = stagesOf(s);
    const phaseIdx = runStages.findIndex(([, ps]) => ps.includes(s.phase));
    const bad = ["failed", "terminated", "lost"].includes(s.state);
    const stages = h("div", { class: "stages" }, runStages.map(([label], i) => {
      let cls = "stage";
      if (i < phaseIdx || (s.phase === "DONE" && i === phaseIdx)) cls += " done";
      else if (i === phaseIdx) cls += bad ? " failed" : " current";
      return h("div", { class: cls }, h("div", { class: "bar" }), label);
    }));

    const p = progressOf(s);
    const sl = s.slurm || {};
    const pr = s.params || {};
    const dl = (k, v) => (v ? [h("dt", {}, k), h("dd", {}, v)] : null);
    put(statusPanel, ...callouts,
      phaseIdx >= 0 ? stages : null,
      h("div", { class: "row between", style: "margin-bottom:12px" },
        h("div", {}, h("b", {}, s.step || (s.phase || "").replace(/_/g, " ").toLowerCase() || "No status yet")),
        h("div", { class: "muted small" }, s.checked_at ? `checked ${fmtAgo(s.checked_at)}` : "")),
      p ? h("div", { class: "stack", style: "margin-bottom:14px" }, progressBar(p),
        h("div", { class: "muted small" }, p.label)) : null,
      h("dl", { class: "detail-grid" },
        dl("Slurm job", s.job_id),
        dl("Slurm state", sl.state ? `${sl.state.toLowerCase()}${sl.reason && sl.reason !== "None" ? ` (${sl.reason})` : ""}`
          : s.sacct_state ? `${s.sacct_state.toLowerCase()} (exit ${s.sacct_exit})` : ""),
        dl("Elapsed / limit", sl.elapsed ? `${sl.elapsed} / ${sl.limit}` : ""),
        dl("Node", sl.nodes),
        dl("Started", fmtTime(s.started_at)),
        dl("Last update", s.updated_at ? `${fmtAgo(s.updated_at)}` : ""),
        dl("Scan window", pr.scan_window),
        dl("MS2 mass accuracy", pr.mz_error ? `${pr.mz_error} ppm` : ""),
        dl("MS1 mass accuracy", pr.ms1_error ? `${pr.ms1_error} ppm` : "")));
  };

  const refresh = async () => {
    if (S.conn.status !== "connected") return;
    const r = await attempt(() => api("GET", `/api/runs/${id}`));
    if (r && current(rid)) { run = r; drawStatus(); }
  };

  async function resubmit() {
    if (!confirm("Submit this run to Slurm with its saved config? An existing analysis in the output directory is resumed.")) return;
    const res = await attempt(() => api("POST", `/api/runs/${id}/resubmit`), "Submit");
    if (!res) return;
    if (res.job_id) { toast(`Submitted job ${res.job_id}`, "ok"); run = res.run; drawStatus(); log.reset(); }
    else showValidation("Not submitted", res.validation, res.output);
  }
  async function finalize() {
    if (!confirm("Run final quantitation now, on the files processed so far? The job finishes any files in progress first.")) return;
    const res = await attempt(() => api("POST", `/api/runs/${id}/finalize`), "Finalize");
    if (res) toast("Final quantitation requested; the job picks it up at its next poll.", "ok");
  }
  async function cancel() {
    if (!confirm(`Cancel Slurm job ${run.summary.job_id}? Progress is kept; resubmitting resumes from the current phase.`)) return;
    const r = await attempt(() => api("POST", `/api/runs/${id}/cancel`), "Cancel");
    if (r) { run = r; drawStatus(); toast("Job cancelled", "ok"); }
  }
  async function forget() {
    if (!confirm("Remove this run from the list? Nothing is deleted on the cluster.")) return;
    await attempt(() => api("DELETE", `/api/runs/${id}`));
    location.hash = "#/";
  }

  // -- results --------------------------------------------------------------
  const browser = fileBrowser(run, (path) => dl.start(path));
  const hasReport = () => ((run.summary || {}).final_files || []).includes("report.parquet");
  resultsPanel.replaceChildren(
    h("div", { class: "row between", style: "margin-bottom:8px" },
      h("h2", { style: "margin:0" }, "Output"),
      h("div", { class: "row" },
        h("button", { class: "small", onclick: () => (location.hash = `#/inspect/${id}`) }, "Inspect raw data"),
        h("button", { class: "small", onclick: () => {
          if (!hasReport()) toast("No final/report.parquet yet", "bad");
          else location.hash = `#/analysis/new?run=${id}`;
        } }, "Analyze with proteomeio…"),
        h("button", { class: "small", onclick: () => dl.start(`${run.out_dir}/final`) }, "Download final/"))),
    browser.el);

  drawStatus();
  dl.draw();
  await refresh();
  if (!current(rid)) return;
  log.poll();
  browser.load();
  // Poll fast while the job is live; slowly otherwise (it may be resubmitted
  // from elsewhere).
  every(4000, () => { if (run.summary && run.summary.active) log.poll(); });
  every(10000, () => { if (run.summary && run.summary.active) refresh(); });
  every(60000, () => { if (!(run.summary && run.summary.active)) { refresh(); log.poll(); } });
}

// Job log panel that follows a growing log file. urlFor(query) gives the API
// URL for a read from the current offset.
function logViewer(urlFor, rid) {
  const pre = h("pre", { class: "log" });
  const follow = h("input", { type: "checkbox", checked: true });
  const pathEl = h("div", { class: "muted small mono ellipsis", style: "direction:rtl;text-align:left" });
  const el = h("div", { class: "panel" },
    h("div", { class: "row between", style: "margin-bottom:8px" },
      h("h2", { style: "margin:0" }, "Log"), h("div", { class: "grow" }, pathEl),
      h("label", { class: "check small" }, follow, "Follow")),
    pre);
  const st = { offset: -1, carry: "", path: "", lines: 0 };
  const append = (text) => {
    const atBottom = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 40;
    const parts = (st.carry + text).split("\n");
    st.carry = parts.pop();
    const frag = document.createDocumentFragment();
    for (const line of parts) {
      const cls = /\bERROR\b|Error|Traceback/.test(line) ? "e" : /\bWARNING\b|Warning/.test(line) ? "w"
        : /Phase →|^\[\d+\/\d+\]/.test(line) ? "p" : "";
      frag.append(cls ? h("span", { class: cls }, line + "\n") : line + "\n");
    }
    pre.append(frag);
    st.lines += parts.length;
    while (st.lines > 5000 && pre.firstChild) { pre.firstChild.remove(); st.lines--; }
    if (follow.checked && (atBottom || st.offset < 0)) pre.scrollTop = pre.scrollHeight;
  };
  let busy = false;
  const poll = async () => {
    if (busy || S.conn.status !== "connected") return;
    busy = true;
    try {
      const q = new URLSearchParams({ offset: st.offset });
      if (st.path) q.set("path", st.path);
      const r = await api("GET", urlFor(q));
      if (!current(rid)) return;
      if (r.size < 0) {
        pre.textContent = "No log yet (the job writes one when it starts).";
        return;
      }
      // First read, a new log file (resubmitted job), or a truncated one:
      // start the view over from what the server sent.
      if (st.offset < 0 || r.path !== st.path || r.start !== st.offset) {
        pre.replaceChildren();
        st.carry = "";
        st.lines = 0;
        if (r.start > 0) pre.append(h("span", { class: "muted" }, `… (showing the last ${fmtBytes(r.size - r.start)})\n`));
        st.path = r.path;
        // LRM marks keep the path's slashes in place in the right-to-left
        // (truncate-from-the-left) box.
        pathEl.textContent = `\u200E${r.path}\u200E`;
        pathEl.title = r.path;
      }
      if (r.text) append(r.text);
      st.offset = r.end;
    } catch (e) { /* connection pill reports it */ } finally { busy = false; }
  };
  const reset = () => { st.offset = -1; st.path = ""; pre.replaceChildren(); };
  return { el, poll, reset };
}

// Download list for one owner ({run_id} or {analysis_id}), with progress.
function downloadsPanel(owner, rid) {
  const el = h("div");
  const ownerId = owner.run_id || owner.analysis_id;
  const draw = async () => {
    const all = await attempt(() => api("GET", "/api/downloads"));
    if (!all || !current(rid)) return;
    const mine = all.filter((d) => d.run_id === ownerId);
    if (!mine.length) { el.replaceChildren(); return; }
    el.replaceChildren(h("div", { class: "panel" }, h("h2", {}, "Downloads"),
      h("table", { class: "files" }, mine.map((d) => h("tr", {},
        h("td", { class: "fname" }, d.dest),
        h("td", { class: "size" }, d.state === "running"
          ? `${fmtBytes(d.done_bytes)}${d.total ? ` / ${fmtBytes(d.total)}` : ""}`
          : d.state === "done" ? fmtBytes(d.done_bytes) : ""),
        h("td", { class: "act" }, d.state === "failed"
          ? h("span", { class: "badge failed", title: d.error }, "Failed")
          : d.state === "running" ? h("span", { class: "spinner" })
          : h("button", { class: "small", onclick: () => api("POST", "/api/reveal", { path: d.dest }) },
            navigator.platform.startsWith("Mac") ? "Show in Finder"
              : navigator.platform.startsWith("Win") ? "Show in Explorer" : "Open folder")))))));
    if (mine.some((d) => d.state === "running")) setTimeout(draw, 1500);
  };
  const start = async (path) => {
    const d = await attempt(() => api("POST", "/api/download", { ...owner, path }), "Download");
    if (d) { toast(`Downloading ${path.split("/").pop()}…`); draw(); }
  };
  return { el, draw, start };
}

// Inline remote file browser rooted at a run's OUT_DIR.
function fileBrowser(run, onDownload) {
  const el = h("div");
  const root = run.out_dir.replace(/\/$/, "");
  let path = `${root}/final`;
  const load = async (p) => {
    path = p || path;
    el.replaceChildren(h("div", { class: "muted small" }, h("span", { class: "spinner" }), " Loading…"));
    let res;
    try { res = await api("GET", `/api/ls?${new URLSearchParams({ path })}`); }
    catch (e) { el.replaceChildren(h("div", { class: "muted small" }, e.message)); return; }
    if (res.error && path === `${root}/final`) return load(root); // no final/ yet
    const crumbs = [];
    const rel = res.path.startsWith(root) ? res.path.slice(root.length) : res.path;
    crumbs.push(h("button", { class: "link fname", onclick: () => load(root) }, root.split("/").pop() || "/"));
    let acc = root;
    for (const part of rel.split("/").filter(Boolean)) {
      acc += `/${part}`;
      const target = acc;
      crumbs.push(" / ", h("button", { class: "link fname", onclick: () => load(target) }, part));
    }
    el.replaceChildren(
      h("div", { class: "row", style: "margin-bottom:6px" }, crumbs),
      res.error ? h("div", { class: "muted small" }, res.error)
        : !res.entries.length ? h("div", { class: "muted small" }, "Empty folder")
        : h("table", { class: "files" }, res.entries.filter((e) => !e.name.startsWith(".")).map((e) =>
          h("tr", { class: e.type },
            h("td", { class: "name", onclick: e.type === "dir" ? () => load(`${res.path}/${e.name}`) : null },
              h("span", { class: "fname" }, e.type === "dir" ? `${e.name}/` : e.name),
              /report\.(parquet|tsv)$|\.pg_matrix\.tsv$/.test(e.name) ? h("span", { class: "badge done", style: "margin-left:8px" }, "result") : null),
            h("td", { class: "size" }, e.type === "file" ? fmtBytes(e.size) : ""),
            h("td", { class: "act" }, h("button", { class: "small", onclick: () => onDownload(`${res.path}/${e.name}`) }, "Download"))))));
  };
  return { el, load: () => load() };
}

// ---------------------------------------------------------------------------
// Config editor
// ---------------------------------------------------------------------------

async function viewEditor({ runId }, rid) {
  const view = $("#view");
  view.replaceChildren(h("div", { class: "muted" }, h("span", { class: "spinner" }), " Loading…"));
  let schema;
  try { schema = await getSchema(); }
  catch (e) {
    view.replaceChildren(h("div", { class: "callout bad" }, "Could not load the config schema from the cluster: ", e.message));
    return;
  }
  if (!current(rid)) return;

  const fields = {};
  for (const sec of schema.sections) for (const f of sec.fields) fields[f.key] = f;
  const defaults = Object.fromEntries(Object.values(fields).map((f) => [f.key, f.default]));

  let dir = "", confName = "autodiann.conf";
  if (runId) {
    const run = await attempt(() => api("GET", `/api/runs/${runId}?cached=1`));
    if (!run) return;
    const i = run.conf.lastIndexOf("/");
    dir = run.conf.slice(0, i) || "/";
    confName = run.conf.slice(i + 1);
  }

  const dirInput = h("input", { type: "text", class: "mono", value: dir, placeholder: "/path/to/analysis/directory" });
  const nameInput = h("input", { type: "text", class: "mono", value: confName, style: "width:180px" });
  const loadInfo = h("div", { class: "muted small", style: "margin-top:8px" });
  const formHost = h("div");
  view.replaceChildren(
    h("div", { class: "page-head" },
      h("div", {}, h("h1", {}, runId ? "Edit config" : "New run"),
        h("div", { class: "sub muted" }, "The config is written to the analysis directory on the cluster; the job is submitted from there."))),
    h("div", { class: "panel" },
      h("h2", {}, "Analysis directory"),
      h("div", { class: "row" },
        h("div", { class: "grow" }, dirInput),
        h("button", { onclick: async () => {
          const p = await pickPath({ title: "Choose the analysis directory", mode: "dir", start: dirInput.value || "~" });
          if (p) { dirInput.value = p; loadConf(base); }
        } }, "Browse…"),
        nameInput,
        h("button", { onclick: () => loadConf(), title: "Load the config in this directory (or the template if there is none)" }, "Load"),
        h("button", { onclick: copyConf, title: "Start from the config of another analysis directory" }, "Copy from…")),
      loadInfo),
    formHost);
  dirInput.addEventListener("keydown", (e) => { if (e.key === "Enter") loadConf(); });

  let vals = null;
  let base = null;  // another analysis's config this one is copied from
  const currentDir = () => dirInput.value.trim().replace(/\/+$/, "");

  async function copyConf() {
    const d = currentDir();
    if (!d.startsWith("/")) { toast("Choose the analysis directory first", "bad"); return; }
    const p = await pickPath({ title: "Choose a config to copy (e.g. another analysis's autodiann.conf)", mode: "file",
      start: d.replace(/\/[^/]+$/, "") || "~" });
    if (p) loadConf(p);
  }

  async function loadConf(source) {
    const d = currentDir();
    if (!d.startsWith("/")) { toast("Enter an absolute path for the analysis directory", "bad"); return; }
    dirInput.value = d;
    loadInfo.replaceChildren(h("span", { class: "spinner" }), " Reading config…");
    const res = await attempt(() => api("POST", "/api/conf/load",
      { dir: d, conf_name: nameInput.value.trim(), source: source || "" }), "Load");
    if (!res) { loadInfo.replaceChildren(); return; }
    base = res.source || null;
    vals = { ...defaults, ...res.values };
    const notes = [];
    if (base) {
      // Results of the copied analysis must not be overwritten: move an
      // output directory inside the source analysis to the same place here.
      const srcDir = base.slice(0, base.lastIndexOf("/")) || "/";
      const out = vals.OUT_DIR || "";
      if (srcDir !== d && (out === srcDir || out.startsWith(`${srcDir}/`))) vals.OUT_DIR = d + out.slice(srcDir.length);
      else if (out.startsWith("/") && srcDir !== d) notes.push(h("div", { class: "callout warn", style: "margin-top:8px" },
        "OUT_DIR is still ", h("code", {}, out), " from the copied config; change it unless you mean to reuse that output directory."));
      loadInfo.replaceChildren(h("div", {}, "Copied from ", h("code", {}, base), ". It will be saved as ", h("code", {}, res.conf),
        res.exists ? " (replacing the config there; the old one is kept as .bak)." : ".",
        " Comments and settings not shown here are kept."), ...notes);
    } else {
      if (!res.exists && vals.OUT_DIR === defaults.OUT_DIR) vals.OUT_DIR = `${d}/diann-result`;
      loadInfo.replaceChildren(...(res.exists
        ? ["Editing ", h("code", {}, res.conf), ". Comments and settings not shown here are kept."]
        : ["No config there yet; starting from the template defaults. It will be saved as ", h("code", {}, res.conf), "."]));
    }
    drawForm(d);
  }

  function drawForm(d) {
    const errs = {}, warns = {};
    const showAdv = h("input", { type: "checkbox" });
    const result = h("div");
    const sectionEls = [];
    const fieldEls = {};

    const visible = (f) => !f.when || Object.entries(f.when).every(([k, v]) => vals[k] === v);
    const refreshVisibility = () => {
      for (const [k, el] of Object.entries(fieldEls)) {
        const f = fields[k];
        el.hidden = !visible(f) || (f.advanced && !showAdv.checked);
      }
      for (const s of sectionEls) s.el.hidden = s.keys.every((k) => fieldEls[k].hidden);
    };
    showAdv.addEventListener("change", refreshVisibility);

    for (const sec of schema.sections) {
      const keys = sec.fields.map((f) => f.key);
      const el = h("div", { class: "panel section" }, h("h2", {}, sec.title),
        sec.description ? h("div", { class: "desc muted small" }, sec.description) : null,
        h("div", { class: "fields" }, sec.fields.map((f) => (fieldEls[f.key] = fieldWidget(f)))));
      sectionEls.push({ el, keys });
    }

    function fieldWidget(f) {
      const set = (v) => { vals[f.key] = v; if (Object.values(fields).some((g) => g.when && f.key in g.when)) refreshVisibility(); };
      let input;
      const v = vals[f.key] ?? "";
      if (f.type === "bool") {
        input = h("label", { class: "check" },
          h("input", { type: "checkbox", checked: v === "true", onchange: (e) => set(e.target.checked ? "true" : "false") }),
          h("span", { class: "small" }, v === "true" ? "on" : "off"));
        input.querySelector("input").addEventListener("change", (e) => (input.querySelector("span").textContent = e.target.checked ? "on" : "off"));
      } else if (f.type === "enum") {
        input = h("select", { onchange: (e) => set(e.target.value) },
          f.choices.map((c) => h("option", { value: c }, c === "" ? "(automatic)" : c)));
        input.value = v;
      } else {
        const text = h("input", {
          type: f.secret ? "password" : "text",
          class: ["path", "paths", "list", "string"].includes(f.type) ? "mono" : "",
          value: v, placeholder: f.default && f.default !== v ? `default: ${f.default}` : (f.type === "int" || f.type === "float" ? "(automatic)" : ""),
          oninput: (e) => set(e.target.value),
        });
        if (f.type === "path" || f.type === "paths") {
          input = h("div", { class: "inline" }, text, h("button", {
            type: "button", onclick: async () => {
              const cur = text.value.trim().split(/\s+/).pop() || "~";
              const start = f.path_kind === "file" ? cur.replace(/\/[^/]*$/, "") || "~" : cur;
              const p = await pickPath({ title: `Choose ${f.key}`, mode: f.path_kind === "file" ? "file" : "dir", start });
              if (!p) return;
              text.value = f.type === "paths" && text.value.trim() && confirm(`Add to the existing ${f.key} list? (Cancel replaces it.)`)
                ? `${text.value.trim()} ${p}` : p;
              set(text.value);
            },
          }, "Browse…"));
        } else if (f.key === "TOTAL_FILES_EXPECTED") {
          // For runs on data that is already all there.
          const count = h("button", {
            type: "button", title: "Set to the number of raw files now in RAW_DIR that pass WHITELIST and BLACKLIST",
            onclick: async () => {
              count.disabled = true;
              const v = await attempt(() => api("POST", "/api/validate",
                { dir: d, conf_name: nameInput.value.trim(), values: vals }), "Count files");
              count.disabled = false;
              if (!v) return;
              const n = (v.info || {}).raw_files_found;
              if (n === undefined) { toast("None of the RAW_DIR directories exist", "bad"); return; }
              if (+n === 0) { toast("No raw files in RAW_DIR match WHITELIST/BLACKLIST", "bad"); return; }
              text.value = String(n);
              set(text.value);
              toast(`${n} matching raw file(s) in RAW_DIR`, "ok");
            },
          }, "Count files");
          input = h("div", { class: "inline" }, text, count);
        } else input = text;
      }
      const [first, rest] = splitHelp(f.help || "");
      const wide = ["MOD_FLAGS", "MULTIPLEX_CHANNELS"].includes(f.key) || f.type === "path" || f.type === "paths";
      return h("div", { class: `field${wide ? " wide" : ""}${f.danger ? " danger" : ""}`, "data-key": f.key },
        h("label", { class: "name" }, f.key, f.required ? " *" : ""),
        input,
        first ? h("div", { class: "help" }, rest
          ? h("details", {}, h("summary", {}, first), rest) : first) : null,
        h("div", { class: "err" }), h("div", { class: "wrn" }));
    }

    const showFieldIssues = (validation) => {
      for (const el of Object.values(fieldEls)) {
        el.classList.remove("has-err");
        $(".err", el).textContent = "";
        $(".wrn", el).textContent = "";
      }
      for (const e of validation.errors || []) {
        const el = fieldEls[e.key];
        if (el) { el.classList.add("has-err"); $(".err", el).textContent += `${e.message} `; el.hidden = false; }
      }
      for (const w of validation.warnings || []) {
        const el = fieldEls[w.key];
        if (el) $(".wrn", el).textContent += `${w.message} `;
      }
    };

    const busy = (on) => buttons.forEach((b) => (b.disabled = on));
    const payload = (extra) => ({ dir: d, conf_name: nameInput.value.trim(), values: vals, base: base || "", ...extra });

    async function doValidate() {
      busy(true);
      result.replaceChildren(h("div", { class: "muted" }, h("span", { class: "spinner" }), " Validating on the cluster…"));
      const v = await attempt(() => api("POST", "/api/validate", payload()), "Validate");
      busy(false);
      if (!v) { result.replaceChildren(); return null; }
      showFieldIssues(v);
      result.replaceChildren(validationSummary(v, fields));
      return v;
    }
    async function doSave(submit) {
      if (submit) {
        const v = await doValidate();
        if (!v) return;
        if (!v.ok) { toast("Fix the errors before submitting", "bad"); scrollToIssue(); return; }
        const danger = Object.values(fields).filter((f) => f.danger && vals[f.key] === "true").map((f) => f.key);
        const msg = [`Submit this run to Slurm from ${d}?`];
        if (v.warnings.length) msg.push(`\n${v.warnings.length} warning(s):\n- ${v.warnings.map((w) => w.message).join("\n- ")}`);
        if (danger.length) msg.push(`\n${danger.join(", ")} is on. RERUN_FROM_SCRATCH deletes the existing intermediate results.`);
        if (!confirm(msg.join("\n"))) return;
      }
      busy(true);
      const res = await attempt(() => api("POST", "/api/submit",
        payload({ submit, follow_ups: submit ? follow : {} })), submit ? "Submit" : "Save");
      busy(false);
      if (!res) return;
      for (const [kind, err] of Object.entries(res.follow_ups || {}))
        if (err) toast(`Could not set up the ${kind === "analysis" ? "analysis" : "inspection index"} for when the run finishes: ${err}`, "bad");
      showFieldIssues(res.validation);
      if (submit && !res.job_id) {
        result.replaceChildren(validationSummary(res.validation, fields, res.output));
        scrollToIssue();
        return;
      }
      if (submit) { toast(`Submitted job ${res.job_id}`, "ok"); location.hash = `#/run/${res.run.id}`; }
      else {
        toast("Config saved", "ok");
        result.replaceChildren(validationSummary(res.validation, fields));
      }
    }
    const scrollToIssue = () => {
      const el = view.querySelector(".field.has-err") || result;
      el.scrollIntoView({ behavior: "smooth", block: "center" });
    };

    // Jobs autodiann queues itself when the pipeline finishes.
    const follow = { analysis: false, inspect: false };
    const followBox = (key, label, help) => h("label", { class: "check", style: "align-items:flex-start;margin-bottom:8px" },
      h("input", { type: "checkbox", onchange: (e) => (follow[key] = e.target.checked) }),
      h("span", {}, label, h("div", { class: "help" }, help)));
    const followPanel = h("div", { class: "panel section" }, h("h2", {}, "When the run finishes"),
      h("div", { class: "desc muted small" }, "Submitted by the autodiann job itself once the pipeline is done, so this window doesn't need to stay open. Applies when you submit."),
      followBox("analysis", "Queue a proteomeio analysis",
        "Default settings, every processed run, no conditions (so no differential abundance). It appears under Analysis; edit it to assign conditions and run it again."),
      followBox("inspect", "Build the raw-data inspection index",
        "Converts the raw files and indexes the final report, as Prepare on the Inspect page does."));

    const buttons = [
      h("button", { onclick: doValidate }, "Validate"),
      h("button", { onclick: () => doSave(false) }, "Save"),
      h("button", { class: "primary", onclick: () => doSave(true) }, "Save & submit"),
    ];
    formHost.replaceChildren(
      h("div", { class: "row", style: "margin-bottom:12px" },
        h("label", { class: "check small" }, showAdv, "Show advanced settings")),
      ...sectionEls.map((s) => s.el),
      followPanel,
      result,
      h("div", { class: "actionbar" }, h("span", { class: "muted small grow" }, `${d}/${nameInput.value.trim()}`), ...buttons));
    refreshVisibility();
  }

  if (dir) loadConf();
}

// Config comments are hard-wrapped: rejoin them, keeping indented lines (tables,
// lists) on their own lines, then split off the first sentence as a summary.
function splitHelp(help) {
  let text = "";
  for (const line of help.trim().split("\n")) {
    text = !text ? line : /^\s|^$/.test(line) || /^$/.test(text.slice(-1)) ? `${text}\n${line}` : `${text} ${line}`;
  }
  const m = text.match(/^([^\n]+?[.:])\s+(?=[A-Z(])/);
  if (m) return [m[1], text.slice(m[0].length)];
  const nl = text.indexOf("\n");
  return nl < 0 ? [text, ""] : [text.slice(0, nl), text.slice(nl + 1)];
}

function validationSummary(v, fields, output) {
  const items = (list) => h("ul", {}, list.map((e) =>
    h("li", {}, fields && fields[e.key] ? h("code", {}, e.key) : null, fields && fields[e.key] ? " " : null, e.message)));
  const info = v.info || {};
  return h("div", { class: "panel" },
    h("h2", {}, v.ok ? "Config looks good" : "Config has problems"),
    v.errors && v.errors.length ? h("div", { class: "callout bad" }, h("b", {}, `${v.errors.length} error(s)`), items(v.errors)) : null,
    v.warnings && v.warnings.length ? h("div", { class: "callout warn" }, h("b", {}, `${v.warnings.length} warning(s)`), items(v.warnings)) : null,
    v.ok && !(v.warnings || []).length ? h("div", { class: "callout ok" }, "No problems found.") : null,
    h("div", { class: "muted small" },
      info.raw_files_found !== undefined ? h("div", {}, `Raw files found so far (after WHITELIST/BLACKLIST): ${info.raw_files_found}`) : null,
      info.existing_phase ? h("div", {}, `Existing analysis in OUT_DIR, at phase ${info.existing_phase}`) : null),
    output ? h("pre", { class: "log", style: "height:auto;max-height:200px;margin-top:10px" }, output) : null);
}

function showValidation(title, v, output) {
  const m = modal(title, validationSummary(v || { errors: [], warnings: [] }, null, output),
    [h("button", { onclick: () => m.close() }, "Close")]);
}


// ---------------------------------------------------------------------------
// proteomeio analyses
// ---------------------------------------------------------------------------
// An analysis runs proteomeio's stages (load, run QC, feature cut, quant, DE,
// plots, GO, ...) on the cluster. The page edits a draft of the analysis
// config; saving writes it to the analysis folder, and the cluster reports
// each stage as current (its outputs match the saved settings), stale (made
// with other settings or from other upstream outputs), not run, running or
// failed. Running a stage reruns it and any stale stage it reads; stages after
// it turn stale until they are run.

async function getPioSpec(reload) {
  if (!S.pioSpec || reload) S.pioSpec = await api("GET", `/api/pio/spec${reload ? "?reload=1" : ""}`);
  return S.pioSpec;
}

const fileUrl = (path, v) => `/api/file?${new URLSearchParams({ path, token: S.token, ...(v ? { v } : {}) })}`;

const STAGE_STATE = {
  current: ["Current", "done"], stale: ["Stale", "terminated"], missing: ["Not run", ""],
  running: ["Running", "running"], failed: ["Failed", "failed"], interrupted: ["Interrupted", "failed"],
  off: ["Off", ""], "n/a": ["Not applicable", ""], edited: ["Edited, not saved", "queued"],
};
const stageBadge = (state) => h("span", { class: `badge ${(STAGE_STATE[state] || [])[1] || ""}` },
  (STAGE_STATE[state] || [state])[0]);

// Where an analysis is, in one line (lists).
function pioSummary(st) {
  const on = ((st && st.stages) || []).filter((s) => !["off", "n/a"].includes(s.state));
  if (!on.length) return (st && st.stage_error) || "—";
  const running = on.find((s) => s.state === "running");
  if (running && st.active) return `Running: ${running.id}`;
  const failed = on.find((s) => s.state === "failed");
  if (failed) return `${failed.id} failed`;
  return `${on.filter((s) => s.state === "current").length} / ${on.length} stages current`;
}

async function viewAnalyses(rid) {
  const view = $("#view");
  const list = h("div", { class: "runs" });
  view.replaceChildren(
    h("div", { class: "page-head" },
      h("div", {}, h("h1", {}, "Analysis"),
        h("div", { class: "sub muted" }, "proteomeio on DIA-NN reports, run stage by stage as Slurm jobs.")),
      h("div", { class: "row" },
        h("button", { onclick: openAnalysisFolder }, "Open analysis folder…"),
        h("button", { class: "primary", onclick: () => (location.hash = "#/analysis/new") }, "New analysis"))),
    list);
  const draw = (items) => {
    if (!current(rid)) return;
    if (!items.length) {
      list.replaceChildren(h("div", { class: "panel empty" },
        h("p", {}, "No analyses yet."),
        h("p", {}, "Start one from a finished run (", h("b", {}, "Analyze with proteomeio"),
          " on its page), or with ", h("a", { href: "#/analysis/new" }, "New analysis"), " for any report.parquet.")));
      return;
    }
    list.replaceChildren(...items.map((a) => {
      const st = a.status || {};
      return h("div", { class: "panel run-card", onclick: () => (location.hash = `#/analysis/${a.id}`) },
        h("div", { class: "grow" }, h("div", { class: "name ellipsis" }, a.name),
          h("div", { class: "muted small mono ellipsis", title: a.out_dir }, a.out_dir)),
        h("div", {}, badge(st.state)),
        h("div", { class: "grow small ellipsis" }, pioSummary(st)),
        h("div", { class: "muted small", style: "text-align:right" },
          st.job_id ? h("div", {}, `job ${st.job_id}`) : null,
          st.updated_at ? h("div", {}, fmtAgo(st.updated_at)) : null));
    }));
  };
  draw(await api("GET", "/api/pio"));
  if (!current(rid)) return;
  const refresh = async () => {
    if (S.conn.status !== "connected") return;
    try { draw(await api("POST", "/api/pio/refresh")); } catch (e) { /* pill */ }
  };
  refresh();
  every(30000, refresh);
}

async function openAnalysisFolder() {
  const dir = await pickPath({ title: "Open an analysis folder (contains analysis.json)", mode: "dir" });
  if (!dir) return;
  const a = await attempt(() => api("POST", "/api/pio/load", { out_dir: dir }), "Open");
  if (a) location.hash = `#/analysis/${a.id}`;
}

// -- tables ------------------------------------------------------------------

function parseDelimited(text, sep) {
  const rows = [];
  let row = [], cell = "", quoted = false;
  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (quoted) {
      if (c === '"') { if (text[i + 1] === '"') { cell += '"'; i++; } else quoted = false; } else cell += c;
    } else if (c === '"') quoted = true;
    else if (c === sep) { row.push(cell); cell = ""; }
    else if (c === "\n") { row.push(cell); rows.push(row); row = []; cell = ""; }
    else if (c !== "\r") cell += c;
  }
  if (cell || row.length) { row.push(cell); rows.push(row); }
  return rows;
}

const cellValue = (v) => (v === undefined || v === "" ? null
  : /^-?(\d+\.?\d*|\.\d+)(e[-+]?\d+)?$/i.test(v) ? +v : v === "True" ? true : v === "False" ? false : v);

// Rows of a CSV/TSV on the cluster as objects (the first header cell, often
// an index without a name, becomes "(index)").
async function fetchTable(path, v) {
  const r = await fetch(fileUrl(path, v));
  if (!r.ok) throw new Error(`${r.status} reading ${path}`);
  const rows = parseDelimited(await r.text(), path.endsWith(".tsv") ? "\t" : ",");
  const head = (rows.shift() || []).map((k, i) => k || (i === 0 ? "(index)" : `col${i}`));
  return rows.filter((x) => x.length > 1 || x[0]).map((x) => Object.fromEntries(head.map((k, i) => [k, cellValue(x[i])])));
}

const fmtCell = (v) => (typeof v === "number" ? (Number.isInteger(v) ? String(v) : String(+v.toPrecision(4))) : v === true ? "yes" : v === false ? "no" : v);

function showTable(title, path, v, onDownload) {
  const body = h("div", { class: "muted" }, h("span", { class: "spinner" }), " Loading…");
  const m = modal(title, body, [
    onDownload ? h("button", { onclick: () => onDownload(path) }, "Download") : null,
    h("a", { class: "btn", href: fileUrl(path, v), target: "_blank" }, "Open raw"),
    h("button", { onclick: () => m.close() }, "Close")]);
  $("#modal-root").lastChild.querySelector(".modal").style.width = "min(1100px, 100%)";
  fetchTable(path, v).then((rows) => {
    const cap = 3000;
    const cols = Object.keys(rows[0] || {}).map((k) => ({ key: k, label: k, fmt: (r) => fmtCell(r[k]) ?? "—" }));
    body.replaceChildren(
      h("div", { class: "muted small", style: "margin-bottom:6px" }, `${rows.length} rows${rows.length > cap ? ` (showing ${cap})` : ""}`),
      rows.length ? dataTable({ cols, rows: rows.slice(0, cap), maxHeight: 560 }) : h("div", { class: "muted" }, "Empty table."));
  }).catch((e) => body.replaceChildren(h("div", { class: "callout bad" }, e.message)));
}

// -- config helpers ------------------------------------------------------------

const clone = (x) => JSON.parse(JSON.stringify(x));

// cfg with every parameter the spec knows (defaults filled in) and no others.
function normConfig(cfg, spec) {
  const d = spec.defaults;
  const out = { version: d.version, stages: {}, enabled: { ...d.enabled } };
  for (const s of spec.stages) {
    const given = ((cfg || {}).stages || {})[s.id] || {};
    out.stages[s.id] = {};
    for (const f of s.fields) out.stages[s.id][f.key] = f.key in given ? given[f.key] : clone(d.stages[s.id][f.key]);
  }
  for (const k of Object.keys(out.enabled)) if (cfg && cfg.enabled && k in cfg.enabled) out.enabled[k] = !!cfg.enabled[k];
  return out;
}

// A text field's change event fires on mousedown elsewhere (when it loses
// focus). Re-rendering then would replace the button being pressed and
// swallow the click, so re-renders asked for while the mouse is down wait
// until after it.
const pointer = { down: false, queue: [] };
document.addEventListener("mousedown", () => (pointer.down = true), true);
document.addEventListener("mouseup", () => setTimeout(() => {
  pointer.down = false;
  pointer.queue.splice(0).forEach((fn) => fn());
}, 0), true);
const afterPointer = (fn) => (pointer.down ? pointer.queue.push(fn) : fn());

const fieldVisible = (f, vals) => !f.when || Object.entries(f.when).every(([k, v]) =>
  Array.isArray(v) ? v.includes(vals[k]) : vals[k] === v);

// ---------------------------------------------------------------------------
// The analysis page
// ---------------------------------------------------------------------------

async function viewPioWorkspace({ runId, analysisId }, rid) {
  const view = $("#view");
  view.replaceChildren(h("div", { class: "muted" }, h("span", { class: "spinner" }), " Loading…"));
  let specs, run = null, a = null;
  try {
    if (analysisId) a = await api("GET", `/api/pio/${analysisId}?cached=1`);
    specs = await getPioSpec();
    if (runId) run = await api("GET", `/api/runs/${runId}?cached=1`);
  } catch (e) {
    view.replaceChildren(h("div", { class: "callout bad" }, e.message,
      e.code === "not_connected" ? " Connect to the cluster to open analyses (the stages come from its proteomeio)." : ""));
    return;
  }
  if (!current(rid)) return;
  const spec = specs.spec;
  const p = a ? a.params || {} : null;
  const today = new Date().toISOString().slice(0, 10);
  const st = {
    id: a ? a.id : null,
    name: p ? p.name : `${run ? run.name : "analysis"}-${today}`,
    out_dir: p ? p.out_dir : "",
    run_id: p ? p.run_id || "" : runId || "",
    resources: { ...specs.resources, ...(p ? p.resources : {}) },
    config: normConfig(p ? p.config : null, spec),
    saved: p && p.config ? JSON.stringify(normConfig(p.config, spec)) : null,
    status: (a && a.status) || {},
    channels: [], runsNote: "", orgdbs: null,
    open: new Set(), cards: {}, sigs: {}, tables: {},
  };
  if (!p && run) st.config.stages.load.report = `${run.out_dir}/final/report.parquet`;
  const cfgStage = (sid) => st.config.stages[sid];
  const savedCfg = () => (st.saved ? JSON.parse(st.saved) : null);
  const statusOf = (sid) => (st.status.stages || []).find((x) => x.id === sid) || null;
  const report = () => cfgStage("load").report || "";
  const isMx = () => (st.status.multiplexed ?? null) !== null ? !!st.status.multiplexed : st.channels.length >= 2;
  const active = () => !!st.status.active;
  const stageDir = (sid) => `${st.out_dir}/stages/${sid}`;
  const dirty = (sid) => {
    const sv = savedCfg();
    if (!sv) return true;
    const s = spec.stages.find((x) => x.id === sid);
    return JSON.stringify(st.config.stages[sid]) !== JSON.stringify(sv.stages[sid])
      || (s.optional && st.config.enabled[sid] !== sv.enabled[sid]);
  };
  const anyDirty = () => !st.saved || st.saved !== JSON.stringify(st.config);
  const autoOut = () => {
    const base = report().replace(/\/[^/]*$/, "").replace(/\/final$/, "");
    return base ? `${base}/proteomeio/${st.name.replace(/[^A-Za-z0-9._-]+/g, "_")}` : "";
  };
  let outIsAuto = !st.out_dir;
  if (outIsAuto) st.out_dir = autoOut();

  const head = h("div"), envBox = h("div"), setupBox = h("div"), stagesBox = h("div"), resBox = h("div");
  const log = st.id ? logViewer((q) => `/api/pio/${st.id}/log?${q}`, rid) : null;
  const dl = st.id ? downloadsPanel({ analysis_id: st.id }, rid) : null;
  put(view, head, envBox, setupBox, h("h3", { style: "margin:20px 0 10px" }, "Stages"),
    stagesBox, resBox, log ? log.el : null, dl ? dl.el : null);

  // -- header ----------------------------------------------------------------------
  function drawHead() {
    const s = st.status;
    const sl = s.slurm || {};
    const runInfo = s.run && s.run.state === "running" && s.active
      ? Object.entries(s.run.stages || {}).filter(([, v]) => v.state === "running").map(([k]) => k)[0] : null;
    put(head, h("div", { class: "page-head" },
      h("div", { class: "grow" },
        h("div", { class: "row" }, h("h1", {}, st.id ? st.name : "New analysis"), st.id ? badge(s.state) : null,
          runInfo ? h("span", { class: "small muted" }, `running ${runInfo}`) : null),
        h("div", { class: "sub muted small" }, st.id
          ? [s.job_id ? `Slurm job ${s.job_id}` : "No job yet",
            sl.state ? ` · ${sl.state.toLowerCase()} ${sl.elapsed || ""}${sl.nodes ? ` on ${sl.nodes}` : ""}` : "",
            s.updated_at ? ` · updated ${fmtAgo(s.updated_at)}` : ""].join("")
          : "Set the report and output folder, assign samples, then run the stages.")),
      h("div", { class: "row" },
        h("button", { onclick: save, disabled: !anyDirty() || null, title: "Write the settings to the analysis folder without running anything" }, "Save"),
        h("button", { class: "primary", disabled: active() || null, onclick: (e) => submit({}, e.target),
          title: "Run every stage that is stale or not yet run, in order; current stages are kept" }, "Run all"),
        h("button", { disabled: active() || null, title: "Rerun every stage from Load, replacing all current outputs",
          onclick: (e) => confirm("Rerun every stage from the start? Current stage outputs are recomputed.")
            && submit({ force: true }, e.target) }, "Run all from start"),
        s.active ? h("button", { class: "danger", onclick: cancel }, "Cancel job") : null,
        st.id ? h("button", { onclick: () => dl.start(st.out_dir) }, "Download all") : null,
        st.id ? h("button", { class: "link small", onclick: forget }, "Forget") : null)),
    s.note ? h("div", { class: "callout bad" }, s.note) : null,
    s.state === "failed" ? h("div", { class: "callout bad" }, `The last job failed (exit ${s.exit_code}). The failed stage shows the error; the log is below.`) : null,
    s.stage_error && st.id ? h("div", { class: "callout warn small" }, `Stage status: ${s.stage_error}`) : null);
  }

  // -- environment check ---------------------------------------------------------------
  (async () => {
    envBox.replaceChildren(h("div", { class: "muted small", style: "margin-bottom:12px" }, h("span", { class: "spinner" }), " Checking the cluster environment…"));
    try {
      const env = await api("POST", "/api/pio/check");
      if (!current(rid)) return;
      st.orgdbs = env.orgdbs;
      envBox.replaceChildren(env.problems.length
        ? h("div", { class: "callout bad" }, h("b", {}, "The cluster environment can't run proteomeio yet:"),
          h("ul", {}, env.problems.map((x) => h("li", {}, x))),
          h("div", { class: "small", style: "margin-top:6px" }, "Env: ", h("code", {}, env.env_path || "not found"),
            ". You can set everything up now and run once it's fixed."))
        : h("div", { class: "callout ok small" }, "Environment ready: ", h("code", {}, env.env_path), ", proteomeio at ", h("code", {}, env.proteomeio_dir), "."));
      redrawCard("go");
    } catch (e) {
      envBox.replaceChildren(h("div", { class: "callout bad" }, e.message));
    }
  })();

  // -- report and output ------------------------------------------------------------------
  function drawSetup() {
    const nameIn = h("input", { type: "text", value: st.name, disabled: st.id ? true : null });
    const reportIn = h("input", { type: "text", class: "mono", value: report(), placeholder: "/path/to/report.parquet" });
    const outIn = h("input", { type: "text", class: "mono", value: st.out_dir, disabled: st.id ? true : null });
    const setReport = (v) => {
      cfgStage("load").report = v;
      if (outIsAuto && !st.id) outIn.value = st.out_dir = autoOut();
      changed("load");
    };
    nameIn.addEventListener("input", () => { st.name = nameIn.value.trim(); if (outIsAuto) outIn.value = st.out_dir = autoOut(); });
    reportIn.addEventListener("input", () => setReport(reportIn.value.trim()));
    // A new analysis gets a samples table from the report; an existing one
    // merges the report's runs into its table, if it has one.
    reportIn.addEventListener("change", () => loadRuns(!st.id || !!cfgStage("qc").samples));
    outIn.addEventListener("input", () => { st.out_dir = outIn.value.trim(); outIsAuto = false; });
    const runSel = h("select", { onchange: () => {
      const r = (S.runsCache || []).find((x) => x.id === runSel.value);
      st.run_id = r ? r.id : "";
      if (!r) return;
      if (!st.id && !p) { nameIn.value = st.name = `${r.name}-${today}`; }
      reportIn.value = `${r.out_dir}/final/report.parquet`;
      setReport(reportIn.value);
      loadRuns();
    } }, h("option", { value: "" }, "(other report)"));
    (async () => {
      try { S.runsCache = await api("GET", "/api/runs"); } catch (e) { return; }
      if (!current(rid)) return;
      runSel.append(...S.runsCache.map((r) => {
        const done = ((r.summary || {}).final_files || []).includes("report.parquet");
        return h("option", { value: r.id }, `${r.name}${done ? "" : " (no final report yet)"}`);
      }));
      runSel.value = st.run_id && S.runsCache.some((r) => r.id === st.run_id) ? st.run_id : "";
    })();
    put(setupBox, h("div", { class: "panel" }, h("h2", {}, "Report and output"),
      h("div", { class: "fields" },
        h("div", { class: "field" }, h("label", { class: "name" }, "Name"), nameIn),
        h("div", { class: "field" }, h("label", { class: "name" }, "From run"), runSel,
          h("div", { class: "help" }, "Fills in the run's final report.")),
        h("div", { class: "field wide" }, h("label", { class: "name" }, "DIA-NN report"),
          h("div", { class: "inline" }, reportIn, h("button", { onclick: async () => {
            const path = await pickPath({ title: "Choose report.parquet", mode: "file", start: report().replace(/\/[^/]*$/, "") || "~" });
            if (path) { reportIn.value = path; runSel.value = st.run_id = ""; setReport(path); loadRuns(); }
          } }, "Browse…")),
          h("div", { class: "help" }, "A parameter of the Load stage: changing it makes every stage stale.")),
        h("div", { class: "field wide" }, h("label", { class: "name" }, "Output folder"),
          st.id ? outIn : h("div", { class: "inline" }, outIn, h("button", { onclick: async () => {
            const path = await pickPath({ title: "Choose the output folder", mode: "dir", start: st.out_dir.replace(/\/[^/]*$/, "") || "~" });
            if (path) { outIn.value = path; st.out_dir = path; outIsAuto = false; }
          } }, "Browse…")),
          h("div", { class: "help" }, st.id ? "Fixed once saved: the stage outputs live here. Open another folder for a separate analysis."
            : "Settings, stage outputs and job logs are written here.")))));
  }

  // -- samples (qc stage) -----------------------------------------------------------------
  const excludedBy = (r) => (cfgStage("load").contam_keywords || []).find((k) => r.includes(k));
  const conditions = () => [...new Set((cfgStage("qc").samples || []).filter((x) => x.include && x.condition && x.condition !== "unknown").map((x) => x.condition))].sort();

  // Run names and channels from the report. fill: (re)build the samples
  // table from them, keeping what is set for runs already in it.
  async function loadRuns(fill) {
    if (!report().startsWith("/")) return;
    const res = await attempt(() => api("POST", "/api/pio/runs", { report: report(), run_id: st.run_id }), "Runs");
    if (!res || !current(rid)) return;
    st.channels = res.channels;
    st.runsNote = res.note || "";
    if (fill) {
      const qc = cfgStage("qc");
      const old = Object.fromEntries((qc.samples || []).map((x) => [x.run, x]));
      qc.samples = res.runs.map((r) => old[r] || { run: r, include: true, batch: "all", condition: "unknown", time: null });
      changed("qc");
    }
    drawStages();
  }

  // Rows of a finished stage's table ([] until fetched; the qc card is
  // redrawn when they arrive). Fetched once per stage finish.
  function stageRows(sid, file) {
    const ss = statusOf(sid);
    if (!st.id || !ss || !ss.record) return [];
    const key = `${sid}/${file}@${ss.record.finished}`;
    if (!(key in st.tables)) {
      st.tables[key] = [];
      fetchTable(`${stageDir(sid)}/${file}`, ss.record.finished)
        .then((rows) => { st.tables[key] = rows; if (current(rid)) redrawCard("qc"); })
        .catch(() => {});
    }
    return st.tables[key];
  }

  function samplesEditor() {
    const qc = cfgStage("qc");
    const box = h("div", { style: "margin-top:12px" });
    if (!qc.samples) {
      box.append(h("div", { class: "callout info small" }, "No samples table: every run goes forward with one batch and no conditions (no differential abundance). ",
        h("button", { class: "small", onclick: () => loadRuns(true), disabled: !report().startsWith("/") || null }, "Load runs from the report")));
      return box;
    }
    const withTime = isMx() && st.config.enabled.turnover;
    const ids = Object.fromEntries(stageRows("load", "runs.csv").map((r) => [String(r.Run), r]));
    const decisions = Object.fromEntries(stageRows("qc", "runs.csv").map((r) => [String(r.Run), r]));
    const qcStale = (statusOf("qc") || {}).state !== "current" || dirty("qc");
    const sub = h("input", { type: "text", placeholder: "run-name substring", style: "width:200px" });
    const label = h("input", { type: "text", placeholder: "label", style: "width:160px" });
    const apply = (field) => {
      const k = sub.value.trim(), v = label.value.trim();
      if (!k || !v) { toast("Give a run-name substring and a label", "bad"); return; }
      let n = 0;
      for (const x of qc.samples) if (x.run.includes(k)) { x[field] = v; n++; }
      toast(`${field} set on ${n} run(s)`);
      drawRows();
      drawCounts();
      changed("qc");
    };
    const countsEl = h("div", { class: "muted small" });
    const drawCounts = () => {
      const c = {};
      for (const x of qc.samples) if (x.include) c[x.condition || "unknown"] = (c[x.condition || "unknown"] || 0) + 1;
      const parts = Object.entries(c).map(([k, v]) => `${k}: ${v}`);
      const nOut = qc.samples.filter((x) => !x.include).length;
      if (nOut) parts.push(`left out: ${nOut}`);
      const nKept = Object.values(decisions).filter((d) => d.kept).length;
      if (Object.keys(decisions).length) parts.push(`last run QC kept ${nKept} / ${Object.keys(decisions).length}${qcStale ? " (stale)" : ""}`);
      countsEl.textContent = parts.join(" · ");
    };
    drawCounts();
    const cell = (x, field, w) => h("input", {
      type: "text", value: x[field] ?? "", style: `width:${w}`,
      oninput: (e) => { x[field] = field === "time" ? (e.target.value.trim() === "" ? null : e.target.value.trim()) : e.target.value; drawCounts(); changed("qc"); },
    });
    const override = (run) => qc.force_keep.includes(run) ? "keep" : qc.force_drop.includes(run) ? "drop" : "";
    const setOverride = (run, v) => {
      qc.force_keep = qc.force_keep.filter((r) => r !== run);
      qc.force_drop = qc.force_drop.filter((r) => r !== run);
      if (v === "keep") qc.force_keep.push(run);
      if (v === "drop") qc.force_drop.push(run);
      changed("qc");
    };
    const th = (t, title) => h("td", { class: "muted small", title: title || null }, t);
    const rowsBox = h("div", { style: "max-height:460px;overflow:auto;margin-top:8px" });
    const drawRows = () => put(rowsBox,
        h("table", { class: "files" },
          h("tr", {}, th("Use"), th("Run"), th("Condition"), th("Batch"), withTime ? th("Pulse time") : null,
            th("Peptides", "Identified peptides (Load stage)"), th("Proteins", "Identified protein groups (Load stage)"),
            th("Run QC", "Outcome of the last run QC"), th("Override", "Always keep or drop this run, whatever the filters say")),
          qc.samples.map((x) => {
            const id = ids[x.run] || {}, d = decisions[x.run];
            const ex = excludedBy(x.run);
            return h("tr", {},
              h("td", {}, h("input", { type: "checkbox", checked: x.include, onchange: (e) => { x.include = e.target.checked; drawCounts(); changed("qc"); } })),
              h("td", { class: "fname" }, x.run,
                ex ? h("div", { class: "small", style: "color:var(--warn);font-family:inherit" }, `Excluded by name ("${ex}", Load and clean)`) : null,
                id.duplicate_of ? h("div", { class: "small", style: "color:var(--warn);font-family:inherit" }, `Same content as ${id.duplicate_of}`) : null),
              h("td", {}, cell(x, "condition", "140px")),
              h("td", {}, cell(x, "batch", "100px")),
              withTime ? h("td", {}, cell(x, "time", "70px")) : null,
              h("td", { class: "small" }, id.n_peptides ?? "—"),
              h("td", { class: "small" }, id.n_protein_groups ?? "—"),
              h("td", { class: "small", style: d ? `color:var(${d.kept ? "--ok" : "--bad"})${qcStale ? ";opacity:.6" : ""}` : "" },
                d ? (d.kept ? (d.reason || "kept") : d.reason || "dropped") : "—"),
              h("td", {}, (() => {
                const sel = h("select", { class: "small", onchange: (e) => setOverride(x.run, e.target.value) },
                  h("option", { value: "" }, "auto"), h("option", { value: "keep" }, "keep"), h("option", { value: "drop" }, "drop"));
                sel.value = override(x.run);
                return sel;
              })()));
          })));
    drawRows();
    st.drawSampleRows = () => { if (rowsBox.isConnected) drawRows(); };
    put(box,
      st.runsNote ? h("div", { class: "callout warn small" }, st.runsNote) : null,
      h("div", { class: "row small", style: "margin-bottom:10px" },
        "Runs containing", sub, "→", label,
        h("button", { class: "small", onclick: () => apply("condition") }, "Set condition"),
        h("button", { class: "small", onclick: () => apply("batch") }, "Set batch"),
        h("button", { class: "small", onclick: () => loadRuns(true), title: "Add runs from the report that are not in the table" }, "Reload runs"),
        h("button", { class: "small link", onclick: () => { if (confirm("Drop the samples table? Every run then goes forward with one batch and no conditions.")) { qc.samples = null; changed("qc", true); } } }, "Clear table")),
      countsEl,
      rowsBox,
      h("div", { class: "help muted small", style: "margin-top:8px" },
        "Unticked runs are left out. A batch label shared by every run adds no batch term; differential abundance needs two conditions. ",
        "Peptide and protein counts come from the Load stage; Run QC shows the last decision for each run."));
    return box;
  }

  // -- parameter fields ---------------------------------------------------------------------
  function fieldInput(sid, f) {
    const vals = cfgStage(sid);
    const v = vals[f.key];
    const set = (x, redraw) => { vals[f.key] = x; changed(sid, redraw); };
    if (f.type === "bool") return h("label", { class: "check" },
      h("input", { type: "checkbox", checked: !!v, onchange: (e) => set(e.target.checked, true) }), h("span", { class: "small" }, f.label));
    if (f.type === "enum" || f.type === "condition") {
      const choices = () => {
        if (f.type !== "condition") return f.choices;
        const c = ["", ...conditions()];
        return vals[f.key] && !c.includes(vals[f.key]) ? [...c, vals[f.key]] : c;
      };
      const fill = (sel) => {
        sel.replaceChildren(...choices().map((c) => h("option", { value: c }, (f.labels && f.labels[c]) || c || "(choose)")));
        sel.value = vals[f.key] ?? "";
      };
      // Conditions come from the samples table, which may have changed.
      const sel = h("select", { onchange: (e) => set(e.target.value, true),
        onmousedown: f.type === "condition" ? (e) => fill(e.target) : null,
        onfocus: f.type === "condition" ? (e) => fill(e.target) : null });
      fill(sel);
      return sel;
    }
    if (f.type === "multi") {
      const on = new Set(v || []);
      return h("div", { class: "row" }, f.choices.map((c) => h("label", { class: "check small" },
        h("input", { type: "checkbox", checked: on.has(c), onchange: (e) => {
          e.target.checked ? on.add(c) : on.delete(c);
          set(f.choices.filter((x) => on.has(x)));
        } }), (f.labels && f.labels[c]) || c)));
    }
    const shown = f.type === "list" ? (v || []).join(" ") : v ?? "";
    const parse = (text) => {
      if (f.type === "list") return text.replace(/,/g, " ").split(/\s+/).filter(Boolean);
      if (f.type === "int" || f.type === "float") {
        const t = text.trim();
        if (t === "") return f.optional ? null : t;
        return isFinite(+t) ? +t : t;  // left as text: the cluster reports it
      }
      return text;
    };
    const input = h("input", { type: "text", class: f.type === "path" || f.type === "list" ? "mono" : "", value: shown,
      placeholder: f.placeholder || (f.optional ? "(automatic)" : ""),
      oninput: (e) => set(parse(e.target.value)),
      onchange: f.key === "contam_keywords" ? () => st.drawSampleRows && afterPointer(st.drawSampleRows) : null });
    if (f.type !== "path") return input;
    return h("div", { class: "inline" }, input, h("button", { onclick: async () => {
      const path = await pickPath({ title: f.label, mode: "file", start: (input.value || "~").replace(/\/[^/]*$/, "") || "~" });
      if (path) { input.value = path; set(path); }
    } }, "Browse…"));
  }

  function fieldsBlock(s) {
    const vals = cfgStage(s.id);
    const show = s.fields.filter((f) => !f.hidden && f.type !== "samples" && f.type !== "mapping"
      && !(f.key === "report" && s.id === "load") && (!f.multiplex || isMx()) && fieldVisible(f, vals));
    const field = (f) => h("div", { class: `field${f.type === "path" ? " wide" : ""}` },
      f.type === "bool" ? null : h("label", { class: "name", style: "font-family:inherit" }, f.label),
      fieldInput(s.id, f),
      f.help ? h("div", { class: "help" }, f.help) : null);
    const basic = show.filter((f) => !f.advanced), adv = show.filter((f) => f.advanced);
    return [
      basic.length ? h("div", { class: "fields", style: "margin-top:12px" }, basic.map(field)) : null,
      adv.length ? h("details", { style: "margin-top:10px" }, h("summary", { class: "small muted", style: "cursor:pointer" }, `Advanced (${adv.length})`),
        h("div", { class: "fields", style: "margin-top:10px" }, adv.map(field))) : null,
    ];
  }

  // -- results ----------------------------------------------------------------------------
  function summaryBlock(sid, sum) {
    if (!sum || !Object.keys(sum).length) return null;
    const fmt = (v) => {
      if (v === null || v === undefined || v === "") return "—";
      if (Array.isArray(v)) return v.length ? v.map((x) => (typeof x === "object" ? Object.entries(x).filter(([, y]) => y !== null && y !== "").map(([k, y]) => `${k} ${fmtCell(y)}`).join(", ") : x)).join("; ") : "none";
      if (typeof v === "object") return Object.keys(v).length ? Object.entries(v).map(([k, y]) => `${k}: ${typeof y === "object" && y !== null ? fmt(y) : fmtCell(y)}`).join(" · ") : "none";
      return fmtCell(v);
    };
    return h("dl", { class: "detail-grid", style: "margin-top:12px" },
      Object.entries(sum).flatMap(([k, v]) => [h("dt", {}, k.replace(/_/g, " ")), h("dd", { class: "small" }, fmt(v))]));
  }

  function resultsBlock(s, ss) {
    const rec = ss && ss.record;
    if (!rec) return null;
    const v = rec.finished;
    const m = rec.manifest || { plots: [], tables: [] };
    const branches = [...new Set([...m.plots, ...m.tables].map((x) => x.branch || ""))];
    const many = branches.length > 1;
    const stale = ss.state !== "current";
    return h("div", { style: "margin-top:14px;border-top:1px solid var(--border);padding-top:10px" },
      h("div", { class: "row between" }, h("b", {}, "Results"),
        h("span", { class: "muted small" }, `${stale ? "From an earlier run with other settings · " : ""}finished ${fmtAgo(rec.finished)} in ${Math.round(rec.seconds)} s`)),
      summaryBlock(s.id, rec.summary),
      branches.map((b) => {
        const plots = m.plots.filter((x) => (x.branch || "") === b), tables = m.tables.filter((x) => (x.branch || "") === b);
        if (!plots.length && !tables.length) return null;
        return h("div", { style: "margin-top:10px" },
          many ? h("div", { class: "small", style: "font-weight:600;margin-bottom:6px" }, b ? `Branch: ${b}` : "All branches") : null,
          plots.length ? h("div", { class: "gallery", style: stale ? "opacity:.7" : "" }, plots.map((x) => {
            const url = fileUrl(`${stageDir(s.id)}/${x.file}`, v);
            return h("figure", { title: x.caption || null }, h("a", { href: url, target: "_blank" }, h("img", { src: url, loading: "lazy", alt: x.title })),
              h("figcaption", { class: "small" }, x.title));
          })) : null,
          tables.length ? h("table", { class: "files", style: "margin-top:8px" }, tables.map((x) => h("tr", {},
            h("td", {}, x.title, x.caption ? h("div", { class: "muted small" }, x.caption) : null),
            h("td", { class: "fname muted small" }, x.file),
            h("td", { class: "size" }, x.rows != null ? `${x.rows} rows` : ""),
            h("td", { class: "act" },
              h("button", { class: "small", onclick: () => showTable(x.title, `${stageDir(s.id)}/${x.file}`, v, dl && dl.start) }, "View"), " ",
              dl ? h("button", { class: "small", onclick: () => dl.start(`${stageDir(s.id)}/${x.file}`) }, "Download") : null)))) : null);
      }));
  }

  // -- stage cards ----------------------------------------------------------------------------
  const stagesShown = () => spec.stages.filter((s) => !s.multiplex || isMx());

  function cardState(s) {
    if (s.optional && !st.config.enabled[s.id]) return "off";
    const ss = statusOf(s.id);
    if (st.id && dirty(s.id)) return "edited";
    if (!st.id) return "missing";
    return ss ? ss.state : "missing";
  }

  function stateNote(s, state) {
    const ss = statusOf(s.id) || {};
    if (state === "edited") return "Save or run to apply";
    if (state === "stale") {
      const parts = [];
      if ((ss.changed || []).length) parts.push(`settings changed: ${ss.changed.join(", ")}`);
      if ((ss.upstream || []).length) parts.push(`upstream changed: ${ss.upstream.join(", ")}`);
      return parts.join("; ") || "made from other inputs";
    }
    if (state === "running") return ss.attempt && ss.attempt.started ? `started ${fmtAgo(ss.attempt.started)}` : "";
    if (state === "failed") return (ss.attempt && ss.attempt.error) || "";
    if (state === "interrupted") return "The job ended while this stage ran";
    if (state === "current" && ss.record) return `finished ${fmtAgo(ss.record.finished)}`;
    return "";
  }

  function drawCard(s) {
    const c = st.cards[s.id] || (st.cards[s.id] = { el: h("div", { class: "panel section" }) });
    const state = cardState(s);
    const open = st.open.has(s.id);
    const ss = statusOf(s.id);
    const canRun = !active() && state !== "off" && state !== "n/a";
    const toggle = () => { open ? st.open.delete(s.id) : st.open.add(s.id); drawCard(s); };
    const sw = s.optional ? h("label", { class: "check small", onclick: (e) => e.stopPropagation() },
      h("input", { type: "checkbox", checked: !!st.config.enabled[s.id], onchange: (e) => {
        st.config.enabled[s.id] = e.target.checked; changed(s.id, true); if (s.id === "turnover") redrawCard("qc");
      } }), "On") : null;
    const hd = h("div", { class: "row between", style: "cursor:pointer", onclick: toggle },
      h("div", { class: "row grow" },
        h("span", { class: "muted", style: "width:14px;display:inline-block" }, open ? "▾" : "▸"),
        h("h2", { style: "margin:0" }, s.title), stageBadge(state),
        h("span", { class: "small muted ellipsis grow", title: stateNote(s, state) }, stateNote(s, state))),
      h("div", { class: "row", onclick: (e) => e.stopPropagation() }, sw,
        h("button", { class: "small", disabled: !canRun || null, onclick: (e) => submit({ stages: [s.id] }, e.target),
          title: "Run this stage (and any stale stage it reads). Stages after it become stale." }, "Run")));
    const body = !open ? null : h("div", {},
      s.desc ? h("div", { class: "muted small", style: "margin-top:6px" }, s.desc) : null,
      fieldsBlock(s),
      s.id === "qc" ? samplesEditor() : null,
      s.id === "go" && st.orgdbs && cfgStage("go").go_method === "clusterprofiler-universe" && !st.orgdbs.includes(cfgStage("go").go_organism)
        ? h("div", { class: "callout warn small", style: "margin-top:10px" }, `The ${cfgStage("go").go_organism} annotation package (org.*.eg.db) is not installed in the env.`) : null,
      ss && ss.state === "failed" && ss.attempt ? h("div", { class: "callout bad small", style: "margin-top:12px" },
        h("b", {}, "This stage failed: "), ss.attempt.error || "",
        ss.attempt.traceback ? h("details", {}, h("summary", { style: "cursor:pointer" }, "Traceback"),
          h("pre", { class: "log", style: "height:auto;max-height:260px" }, ss.attempt.traceback)) : null) : null,
      resultsBlock(s, ss),
      h("div", { class: "row", style: "margin-top:12px" },
        h("button", { class: "small", disabled: !canRun || null, onclick: (e) => submit({ stages: [s.id] }, e.target) }, "Run this stage"),
        h("button", { class: "small", disabled: !canRun || null, onclick: (e) => submit({ through: s.id }, e.target),
          title: "Run every stale stage up to and including this one" }, "Run stale stages through here"),
        h("span", { class: "muted small" }, s.deps.length ? `Reads: ${s.deps.join(", ")}` : "Reads the report")));
    c.el.style.opacity = state === "off" || state === "n/a" ? ".75" : "";
    put(c.el, hd, body);
    st.sigs[s.id] = sigOf(s.id);
  }

  const sigOf = (sid) => {
    const ss = statusOf(sid) || {};
    return JSON.stringify([ss.state, ss.record && ss.record.finished, ss.attempt && ss.attempt.state, active()]);
  };

  // Redraw a card, but never under the user: not while the mouse is down,
  // and not while a field in it has focus (then on focus-out).
  function redrawCard(sid) {
    afterPointer(() => {
      const s = spec.stages.find((x) => x.id === sid);
      const c = st.cards[sid];
      if (!s || !c || !c.el.isConnected || !current(rid)) return;
      if (c.el.contains(document.activeElement) && /^(INPUT|SELECT|TEXTAREA)$/.test(document.activeElement.tagName)) {
        if (!c.pending) {
          c.pending = true;
          c.el.addEventListener("focusout", () => setTimeout(() => {
            c.pending = false;
            if (!c.el.contains(document.activeElement)) redrawCard(sid);
          }, 0), { once: true });
        }
        return;
      }
      drawCard(s);
    });
  }

  function drawStages() {
    const shown = stagesShown();
    for (const s of shown) drawCard(s);
    put(stagesBox, shown.map((s) => st.cards[s.id].el),
      isMx() ? null : h("div", { class: "muted small", style: "margin:-6px 0 16px" },
        "Multiplexed (SILAC / plexDIA) settings and the turnover stage appear for reports with a Channel column."));
  }

  // A stage's draft changed: update the Save button and the stage's badge.
  // redraw: rebuild the whole card (which fields show depends on the value).
  function changed(sid, redraw) {
    drawHead();
    const s = spec.stages.find((x) => x.id === sid);
    const c = st.cards[sid];
    if (!c) return;
    if (redraw) { redrawCard(sid); return; }
    const badgeEl = c.el.firstChild && c.el.firstChild.querySelector(".badge");
    if (badgeEl) badgeEl.replaceWith(stageBadge(cardState(s)));
  }

  // -- resources ----------------------------------------------------------------------------
  function drawResources() {
    const r = st.resources;
    const res = (k, label, w) => h("div", { class: "field", style: `max-width:${w}` }, h("label", { class: "name", style: "font-family:inherit" }, label),
      h("input", { type: "text", class: "mono", value: r[k] ?? "", oninput: (e) => (r[k] = e.target.value.trim()) }));
    put(resBox, h("div", { class: "panel" }, h("h2", {}, "Slurm job"),
      h("div", { class: "row", style: "gap:16px;align-items:flex-start" },
        res("partition", "Partition", "180px"), res("cpus", "CPUs", "100px"), res("mem", "Memory", "120px"), res("time", "Time limit", "160px")),
      h("div", { class: "help muted small", style: "margin-top:6px" }, "Used by every run of this analysis's stages.")));
  }

  // -- actions -------------------------------------------------------------------------------
  const body = (extra) => ({ name: st.name, out_dir: st.out_dir, run_id: st.run_id, resources: st.resources, config: st.config, ...extra });

  function adopt(r) {
    const first = !st.id;
    st.status = r.status || {};
    st.saved = JSON.stringify(normConfig(r.params.config, spec));
    if (first) { location.hash = `#/analysis/${r.id}`; return; }
    drawHead();
    drawStages();
  }

  function preflight() {
    if (!st.name) { toast("Give the analysis a name", "bad"); return false; }
    if (!report().startsWith("/")) { toast("Choose the DIA-NN report", "bad"); return false; }
    if (!st.out_dir.startsWith("/")) { toast("Choose the output folder", "bad"); return false; }
    return true;
  }

  async function save(e) {
    if (!preflight()) return;
    const btn = e && e.target;
    if (btn) btn.disabled = true;
    const r = await attempt(() => api("POST", "/api/pio/save", body()), "Save");
    if (btn) btn.disabled = false;
    if (r && current(rid)) { toast("Saved", "ok"); adopt(r); }
  }

  async function submit(runSpec, btn) {
    if (!preflight()) return;
    const qc = cfgStage("qc");
    const needsDe = !runSpec.stages || runSpec.stages.some((x) => !["load", "qc", "features", "quant"].includes(x));
    if (needsDe && conditions().length < 2 && !isMx()
      && !confirm("Fewer than two conditions are assigned, so there will be no differential abundance or GO. Run anyway?")) return;
    if (qc.samples && !qc.samples.some((x) => x.include) && !qc.force_keep.length) { toast("No runs are ticked in the samples table", "bad"); return; }
    if (btn) btn.disabled = true;
    const r = await attempt(() => api("POST", "/api/pio/submit", body({ run: runSpec })), "Run");
    if (btn) btn.disabled = false;
    if (r && current(rid)) {
      toast(`Submitted job ${r.job_id}`, "ok");
      adopt(r);
      if (log) log.reset();
    }
  }

  async function cancel() {
    if (!confirm(`Cancel Slurm job ${st.status.job_id}? The stage it is running keeps its previous outputs.`)) return;
    const r = await attempt(() => api("POST", `/api/pio/${st.id}/cancel`), "Cancel");
    if (r && current(rid)) { st.status = r.status || {}; drawHead(); drawStages(); }
  }

  async function forget() {
    if (!confirm("Remove this analysis from the list? Its files on the cluster are kept.")) return;
    await attempt(() => api("DELETE", `/api/pio/${st.id}`));
    location.hash = "#/analysis";
  }

  const refresh = async () => {
    if (!st.id || S.conn.status !== "connected") return;
    const r = await attempt(() => api("GET", `/api/pio/${st.id}`));
    if (!r || !current(rid)) return;
    st.status = r.status || {};
    drawHead();
    for (const s of stagesShown()) if (!st.cards[s.id] || st.sigs[s.id] !== sigOf(s.id)) drawCard(s);
    if (stagesShown().some((s) => !st.cards[s.id] || !st.cards[s.id].el.isConnected)) drawStages();
  };

  // Open the first stage that needs attention (and run QC, the one most
  // often tuned).
  const firstOpen = stagesShown().find((s) => !["current", "off", "n/a"].includes(cardState(s)));
  if (firstOpen) st.open.add(firstOpen.id);
  st.open.add("qc");

  drawHead();
  drawSetup();
  drawStages();
  drawResources();
  if (!st.id) { if (report().startsWith("/")) loadRuns(true); return; }
  dl.draw();
  if (report().startsWith("/")) loadRuns(false);
  await refresh();
  if (!current(rid)) return;
  log.poll();
  every(5000, () => { if (active()) { refresh(); log.poll(); } });
  every(60000, () => { if (!active()) { refresh(); log.poll(); } });
}

// ---------------------------------------------------------------------------
// Charts (canvas; no library)
// ---------------------------------------------------------------------------

const cssVar = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

function fmtNum(v) {
  if (v === null || v === undefined || isNaN(v)) return "";
  const a = Math.abs(v);
  if (a >= 1e4) return v.toExponential(1).replace("e+", "e");
  if (a >= 100 || a === 0) return String(Math.round(v));
  return String(+v.toPrecision(3));
}

function niceTicks(a, b, n) {
  const span = b - a;
  if (!(span > 0)) return [a];
  const step0 = span / n;
  const mag = 10 ** Math.floor(Math.log10(step0));
  const e = step0 / mag;
  const step = (e >= 7.5 ? 10 : e >= 3.5 ? 5 : e >= 1.5 ? 2 : 1) * mag;
  const out = [];
  for (let v = Math.ceil(a / step) * step; v <= b + step * 1e-9; v += step) out.push(+v.toFixed(10));
  return out;
}

// chart({kind: "line"|"stick", series: [{label, color, x, y}], xlabel, height,
//        band: [x0, x1], mark: x, peakLabels: [{x, y, text}], onPick(x), describe(i),
//        onRange(x0, x1), onView(view|null)})
// Lines share one x array per series. Hover shows values at the nearest x;
// drag zooms the x range, double-click resets, a plain click calls onPick.
// With onRange, a right-drag (or shift-/ctrl-drag) selects an x range, shown
// as the band. onView reports zooms, so charts can share a view (setView).
function chart(o) {
  const height = o.height || 220;
  const canvas = h("canvas");
  const tip = h("div", { class: "chart-tip", hidden: true });
  const wrap = h("div", { class: "chart", style: `height:${height}px` }, canvas, tip);
  const legend = o.series.length > 1 && o.legend !== false
    ? h("div", { class: "legend" }, o.series.map((s) =>
      h("span", { class: `key${o.onLegend ? " clickable" : ""}${s.bold ? " on" : ""}`, onclick: o.onLegend ? () => o.onLegend(s) : null },
        h("i", { style: s.dash ? `border-top:2px dashed ${s.color};background:none;height:0` : `background:${s.color}` }), s.label)))
    : null;
  const el = h("div", { class: "chart-box" },
    o.title ? h("div", { class: "chart-title" }, o.title) : null, legend, wrap);
  const M = { l: 52, r: 10, t: 10, b: o.xlabel ? 34 : 22 };
  const all = o.series.flatMap((s) => s.x);
  let full = [Math.min(...all), Math.max(...all)];
  if (o.band) full = [Math.min(full[0], o.band[0]), Math.max(full[1], o.band[1])];
  if (!all.length || !(full[1] > full[0])) full = [full[0] - 1 || 0, (full[1] || 0) + 1];
  let view = full.slice();
  let drag = null, hover = null, band = o.band || null, hl = null;
  let W = 0, H = height;

  const sx = (x) => M.l + ((x - view[0]) / (view[1] - view[0])) * (W - M.l - M.r);
  const ix = (px) => view[0] + ((px - M.l) / (W - M.l - M.r)) * (view[1] - view[0]);
  let ymax = 1;
  const sy = (y) => H - M.b - (y / ymax) * (H - M.t - M.b);

  function draw() {
    W = wrap.clientWidth;
    if (!W) return;
    const dpr = window.devicePixelRatio || 1;
    canvas.width = W * dpr; canvas.height = H * dpr;
    canvas.style.width = `${W}px`; canvas.style.height = `${H}px`;
    const g = canvas.getContext("2d");
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    g.clearRect(0, 0, W, H);
    const muted = cssVar("--muted"), grid = cssVar("--border"), text = cssVar("--text");
    g.font = "11px system-ui, sans-serif";

    ymax = 0;
    for (const s of o.series) s.x.forEach((x, i) => { if (x >= view[0] && x <= view[1] && s.y[i] > ymax) ymax = s.y[i]; });
    ymax = (ymax || 1) * (o.kind === "stick" ? 1.15 : 1.06);

    if (band) {
      g.fillStyle = cssVar(o.onRange ? "--warn-bg" : "--idle-bg");
      const a = Math.max(M.l, sx(band[0])), b = Math.min(W - M.r, sx(band[1]));
      if (b > a) g.fillRect(a, M.t, b - a, H - M.t - M.b);
    }
    // Recessive grid and axes.
    g.strokeStyle = grid; g.lineWidth = 1; g.fillStyle = muted;
    g.textAlign = "right"; g.textBaseline = "middle";
    for (const t of niceTicks(0, ymax, 4)) {
      const y = Math.round(sy(t)) + 0.5;
      g.beginPath(); g.moveTo(M.l, y); g.lineTo(W - M.r, y); g.stroke();
      g.fillText(fmtNum(t), M.l - 6, y);
    }
    g.textAlign = "center"; g.textBaseline = "top";
    for (const t of niceTicks(view[0], view[1], Math.max(2, Math.floor((W - M.l) / 80)))) {
      g.fillText(fmtNum(t), sx(t), H - M.b + 5);
    }
    if (o.xlabel) g.fillText(o.xlabel, (M.l + W - M.r) / 2, H - 14);

    g.save();
    g.beginPath(); g.rect(M.l, M.t - 2, W - M.l - M.r, H - M.t - M.b + 2); g.clip();
    if (o.mark !== undefined && o.mark !== null) {
      g.strokeStyle = muted; g.setLineDash([3, 3]);
      const x = Math.round(sx(o.mark)) + 0.5;
      g.beginPath(); g.moveTo(x, M.t); g.lineTo(x, H - M.b); g.stroke();
      g.setLineDash([]);
    }
    if (o.kind === "stick") {
      for (const s of o.series) {
        g.strokeStyle = s.color; g.lineWidth = s.width || 1.5;
        g.beginPath();
        s.x.forEach((x, i) => {
          if (x < view[0] || x > view[1]) return;
          const px = Math.round(sx(x)) + 0.5;
          g.moveTo(px, sy(0)); g.lineTo(px, sy(s.y[i]));
        });
        g.stroke();
      }
      // Direct labels on the most intense annotated peaks, skipping overlaps.
      g.fillStyle = text; g.textAlign = "center"; g.textBaseline = "bottom";
      const placed = [];
      for (const p of (o.peakLabels || []).filter((p) => p.x >= view[0] && p.x <= view[1]).sort((a, b) => b.y - a.y)) {
        const px = sx(p.x), py = sy(p.y) - 3, w = g.measureText(p.text).width + 6;
        if (placed.some((q) => Math.abs(q.x - px) < (q.w + w) / 2 && Math.abs(q.y - py) < 14)) continue;
        placed.push({ x: px, y: py, w });
        g.fillText(p.text, px, py);
        if (placed.length >= 14) break;
      }
    } else {
      g.lineJoin = "round";
      // The emphasised series is drawn last, on top of the others.
      for (const s of [...o.series.filter((s) => !s.bold), ...o.series.filter((s) => s.bold)]) {
        g.strokeStyle = s.color; g.lineWidth = s.width || 2; g.setLineDash(s.dash ? [5, 3] : []);
        g.beginPath();
        let started = false;
        s.x.forEach((x, i) => {
          const px = sx(x), py = sy(s.y[i]);
          if (!started) { g.moveTo(px, py); started = true; } else g.lineTo(px, py);
        });
        g.stroke();
      }
      g.setLineDash([]);
    }
    g.restore();

    if (hl) {  // the peak or range last right-clicked (onContext)
      g.fillStyle = cssVar("--warn"); g.globalAlpha = 0.3;
      const a = sx(hl[0]), b = sx(hl[1]), w = Math.max(4, b - a);
      g.fillRect((a + b - w) / 2, M.t, w, H - M.t - M.b);
      g.globalAlpha = 1;
    }
    if (drag && Math.abs(drag.x1 - drag.x0) > 4) {
      g.fillStyle = cssVar(drag.range ? "--warn" : "--info-bg"); g.globalAlpha = drag.range ? 0.25 : 0.6;
      g.fillRect(Math.min(drag.x0, drag.x1), M.t, Math.abs(drag.x1 - drag.x0), H - M.t - M.b);
      g.globalAlpha = 1;
    }
    if (hover && o.kind !== "stick") {
      g.strokeStyle = muted; g.lineWidth = 1;
      const x = Math.round(sx(hover.x)) + 0.5;
      g.beginPath(); g.moveTo(x, M.t); g.lineTo(x, H - M.b); g.stroke();
      o.series.forEach((s, k) => {
        const i = hover.idx[k], y = s.y[i];
        if (y === undefined || Math.abs(s.x[i] - hover.x) > tolX()) return;
        g.fillStyle = cssVar("--panel"); g.beginPath(); g.arc(sx(s.x[i]), sy(y), 5, 0, 7); g.fill();
        g.fillStyle = s.color; g.beginPath(); g.arc(sx(s.x[i]), sy(y), 3.5, 0, 7); g.fill();
      });
    }
  }

  function nearest(px) {
    const x = ix(px);
    if (o.kind === "stick") {
      let best = null;
      for (const s of o.series) s.x.forEach((v, i) => {
        const d = Math.abs(sx(v) - px);
        if (d < 8 && (!best || s.y[i] > best.y || d < best.d - 3)) best = { s, i, x: v, y: s.y[i], d };
      });
      return best;
    }
    // Each series has its own x grid, so find the nearest point in each.
    const idx = o.series.map((s) => {
      let bi = -1, bd = Infinity;
      s.x.forEach((v, i) => { const d = Math.abs(v - x); if (d < bd) { bd = d; bi = i; } });
      return bi;
    });
    if (!o.series.length || idx[0] < 0) return null;
    return { i: idx[0], idx, x };
  }
  const tolX = () => (8 * (view[1] - view[0])) / Math.max(1, W - M.l - M.r);

  function showTip(e, n) {
    if (!n) { tip.hidden = true; return; }
    let rows;
    if (o.kind === "stick") rows = o.describe ? o.describe(n) : [`${fmtNum(n.x)}: ${fmtNum(n.y)}`];
    else {
      const vals = o.series.map((s, k) => ({ s, v: s.y[n.idx[k]], ok: Math.abs(s.x[n.idx[k]] - n.x) <= tolX() })).filter((r) => r.ok && r.v !== undefined);
      if (vals.length > 12) vals.sort((a, b) => (b.s.bold - a.s.bold) || (b.v - a.v));
      rows = [`${o.xlabel || o.xname || "x"} ${n.x.toFixed(2)}`, ...vals.slice(0, 12)];
      if (vals.length > 12) rows.push(`+ ${vals.length - 12} more`);
    }
    put(tip, rows.map((r) => typeof r === "string" ? h("div", { class: "muted" }, r)
      : h("div", { class: "row tight" }, h("i", { class: "sw", style: `background:${r.s.color}` }), h("span", { class: `grow${r.s.bold ? " strong" : ""}` }, r.s.label), h("b", {}, fmtNum(r.v)))));
    tip.hidden = false;
    const r = wrap.getBoundingClientRect();
    const left = e.clientX - r.left + 14;
    tip.style.left = `${Math.min(left, W - tip.offsetWidth - 4)}px`;
    tip.style.top = `${Math.max(0, e.clientY - r.top - tip.offsetHeight - 8)}px`;
  }

  const px = (e) => e.clientX - canvas.getBoundingClientRect().left;
  canvas.addEventListener("mousedown", (e) => {
    const range = !!(o.onRange || o.onContext) && (e.button === 2 || (e.button === 0 && (e.shiftKey || e.ctrlKey)));
    if (e.button !== 0 && !range) return;
    if (range) e.preventDefault();
    drag = { x0: px(e), x1: px(e), range };
  });
  if (o.onRange || o.onContext) canvas.addEventListener("contextmenu", (e) => e.preventDefault());
  // The stick under the cursor, else the nearest one in view.
  function snap(p) {
    const n = nearest(p);
    if (n) return n;
    let best = null;
    for (const s of o.series) s.x.forEach((v, i) => {
      if (v < view[0] || v > view[1]) return;
      const d = Math.abs(sx(v) - p);
      if (!best || d < best.d) best = { s, i, x: v, y: s.y[i], d };
    });
    return best;
  }
  canvas.addEventListener("mousemove", (e) => {
    if (drag) { drag.x1 = px(e); hover = null; tip.hidden = true; draw(); return; }
    const n = nearest(px(e));
    hover = n && o.kind !== "stick" ? n : null;
    showTip(e, n);
    draw();
  });
  canvas.addEventListener("mouseleave", () => { hover = null; tip.hidden = true; if (!drag) draw(); });
  window.addEventListener("mouseup", (e) => {
    if (!drag) return;
    const d = drag; drag = null;
    if (Math.abs(d.x1 - d.x0) > 4) {
      const a = ix(Math.min(d.x0, d.x1)), b = ix(Math.max(d.x0, d.x1));
      if (b > a && d.range && o.onRange) { band = [a, b]; o.onRange(a, b); }
      else if (b > a && d.range) o.onContext({ range: [a, b] });
      else if (b > a) { view = [a, b]; if (o.onView) o.onView(view.slice()); }
    } else if (d.range && o.onContext && !o.onRange && e.target === canvas) {
      const n = snap(d.x0);
      if (n) o.onContext({ peak: n });
    } else if (o.onPick && !d.range && e.target === canvas) {
      o.onPick(ix(d.x0));
    }
    draw();
  });
  canvas.addEventListener("dblclick", () => { view = full.slice(); if (o.onView) o.onView(null); draw(); });
  new ResizeObserver(() => draw()).observe(wrap);
  return {
    el, draw,
    setBand(b) { band = b; draw(); },
    setView(v) { view = v ? v.slice() : full.slice(); draw(); },
    setHl(r) { hl = r; draw(); },
    getView() { return view[0] === full[0] && view[1] === full[1] ? null : view.slice(); },
  };
}

// Small single-series trend in a table cell (no axes).
function sparkline(x, y, color) {
  const c = h("canvas", { class: "spark", width: 120, height: 28 });
  requestAnimationFrame(() => {
    const dpr = window.devicePixelRatio || 1, W = 120, H = 28;
    c.width = W * dpr; c.height = H * dpr;
    const g = c.getContext("2d");
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    const x0 = Math.min(...x), x1 = Math.max(...x), ym = Math.max(...y) || 1;
    g.strokeStyle = color; g.lineWidth = 1.5; g.beginPath();
    x.forEach((v, i) => {
      const px = ((v - x0) / (x1 - x0 || 1)) * (W - 2) + 1, py = H - 2 - (y[i] / ym) * (H - 4);
      i ? g.lineTo(px, py) : g.moveTo(px, py);
    });
    g.stroke();
  });
  return c;
}

const SERIES = [1, 2, 3, 4, 5, 6, 7, 8].map((i) => `--s${i}`);
const seriesColor = (i) => cssVar(SERIES[i % SERIES.length]);

// dataTable({cols: [{key, label, title, fmt(row), val(row)}], rows, onPick(row),
//            isSel(row), rowClass(row), state, maxHeight})
// Click a header to sort by it (again to reverse); blanks sort last. state
// ({key, dir}) belongs to the caller, so a redrawn table keeps its order.
function dataTable(o) {
  const st = o.state || {};
  const table = h("table", { class: "data" });
  const blank = (v) => v === null || v === undefined || (typeof v === "number" && isNaN(v)) || v === "";
  const draw = () => {
    const c = o.cols.find((c) => c.key === st.key);
    const val = c && (c.val || ((r) => r[c.key]));
    const rows = !c ? o.rows : [...o.rows].sort((a, b) => {
      const x = val(a), y = val(b);
      if (blank(x) || blank(y)) return blank(x) - blank(y);
      return (typeof x === "string" ? x.localeCompare(y) : x - y) * st.dir;
    });
    table.replaceChildren(
      h("tr", {}, o.cols.map((c) => h("th", {
        class: "sortable", title: c.title || null,
        onclick: () => { if (st.key === c.key) st.dir = -st.dir; else { st.key = c.key; st.dir = typeof o.rows[0]?.[c.key] === "string" ? 1 : -1; } draw(); },
      }, c.label, st.key === c.key ? (st.dir < 0 ? " ▾" : " ▴") : ""))),
      ...rows.map((r) => h("tr", {
        class: [o.onPick ? "clickable" : "", o.isSel && o.isSel(r) ? "sel" : "", o.rowClass ? o.rowClass(r) : ""].filter(Boolean).join(" ") || null,
        onclick: o.onPick ? (e) => {
          table.querySelectorAll("tr.sel").forEach((x) => x.classList.remove("sel"));
          e.currentTarget.classList.add("sel");
          o.onPick(r);
        } : null,
      }, o.cols.map((c) => h("td", {}, c.fmt ? c.fmt(r) : blank(r[c.key]) ? "—" : r[c.key])))));
  };
  draw();
  return h("div", { style: `max-height:${o.maxHeight || 320}px;overflow:auto` }, table);
}

const fmtQ = (v) => (v === null || v === undefined ? "—" : v > 0 && v < 1e-3 ? v.toExponential(1) : String(+v.toPrecision(2)));

const covCell = (v) => (v === null || v === undefined ? "—"
  : h("div", { class: "bar-cell narrow" }, h("div", { class: "bar", style: `width:${100 * v}%` }), h("span", {}, `${Math.round(100 * v)}%`)));

// Fragment ladder: the peptide with a tick above each bond a matched b ion
// breaks and below each one a matched y ion breaks.
function ladder(residues, ann) {
  const n = residues.length;
  const by = { b: new Map(), y: new Map() };
  for (const a of ann) {
    const k = parseInt(a.label.slice(1), 10);
    const bond = a.type === "b" ? k : n - k;
    by[a.type].set(bond, [...(by[a.type].get(bond) || []), a.label]);
  }
  let explained = 0;
  const cells = [];
  residues.forEach((r, i) => {
    cells.push(h("span", { class: `res${r.length > 1 ? " mod" : ""}`, title: r.length > 1 ? r : null }, r.replace(/[([].*$/, "").slice(-1)));
    if (i === n - 1) return;
    const b = by.b.get(i + 1), y = by.y.get(i + 1);
    if (b || y) explained++;
    cells.push(h("span", { class: "bond", title: [...(b || []), ...(y || [])].join(", ") || null },
      h("i", { class: `b${b ? " on" : ""}` }), h("i", { class: `y${y ? " on" : ""}` })));
  });
  return h("div", { class: "row", style: "margin:4px 0" }, h("div", { class: "ladder" }, cells),
    h("div", { class: "muted small" }, `${explained} of ${n - 1} bonds explained (b above, y below) · ${new Set(ann.map((a) => a.label)).size} ions matched`));
}

// ---------------------------------------------------------------------------
// Raw-data inspection
// ---------------------------------------------------------------------------

async function viewInspectList(rid) {
  const view = $("#view");
  const list = h("div", { class: "runs" });
  view.replaceChildren(
    h("div", { class: "page-head" },
      h("div", {}, h("h1", {}, "Inspect"),
        h("div", { class: "sub muted" }, "Raw spectra and chromatograms behind a run's identifications."))),
    list);
  const runs = await attempt(() => api("GET", "/api/runs"));
  if (!runs || !current(rid)) return;
  if (!runs.length) {
    list.replaceChildren(h("div", { class: "panel empty" }, h("p", {}, "No runs yet. Add one on the ",
      h("a", { href: "#/" }, "Runs"), " page first.")));
    return;
  }
  list.replaceChildren(...runs.map((r) => {
    const s = r.summary || {};
    return h("div", { class: "panel run-card", onclick: () => (location.hash = `#/inspect/${r.id}`) },
      h("div", { class: "grow" }, h("div", { class: "name ellipsis" }, r.name),
        h("div", { class: "muted small mono ellipsis", title: r.out_dir }, r.out_dir)),
      h("div", {}, badge(s.state)),
      h("div", { class: "muted small" }, (s.final_files || []).includes("report.parquet") ? "report ready" : "no final report yet"));
  }));
}

async function viewInspect(id, rid) {
  const view = $("#view");
  view.replaceChildren(h("div", { class: "muted" }, h("span", { class: "spinner" }), " Loading…"));
  let st;
  try { st = await api("GET", `/api/inspect/${id}`); }
  catch (e) { view.replaceChildren(h("div", { class: "callout bad" }, e.message)); return; }
  if (!current(rid)) return;
  const run = st.run;
  const tolDefault = parseFloat(((run.summary || {}).params || {}).mz_error) || 20;

  const head = h("div"), cachePanel = h("div", { class: "panel" }), qcPanel = h("div"),
    protPanel = h("div", { class: "panel" }), precPanel = h("div", { class: "panel" }), detail = h("div");
  const log = logViewer((q) => {
    if (!q.get("path") && st.log) q.set("path", st.log);
    return `/api/inspect/${id}/log?${q}`;
  }, rid);
  view.replaceChildren(head, cachePanel, qcPanel, protPanel, precPanel, detail, log.el);

  head.replaceChildren(h("div", { class: "page-head" },
    h("div", { class: "grow" },
      h("div", { class: "row" }, h("h1", {}, run.name)),
      h("div", { class: "sub muted small mono" }, "Cache: ", st.cache),
      h("div", { class: "muted small mono" }, "Report: ", st.report)),
    h("div", { class: "row" },
      h("button", { onclick: () => (location.hash = `#/run/${id}`) }, "Run page"))));

  // -- cache ------------------------------------------------------------------
  const res = { ...st.resources };
  const resIn = {};
  const reconvert = h("input", { type: "checkbox" });
  const drawCache = () => {
    const c = st.counts || {};
    const total = st.sources.length;
    const todo = (c.missing || 0) + (c.stale || 0) + (c.failed || 0);
    const conv = st.jobs.find((j) => j.kind === "convert"), idx = st.jobs.find((j) => j.kind === "index");
    const callouts = [];
    if (!st.report_exists && st.run.auto_inspect) callouts.push(h("div", { class: "callout" }, "The index builds automatically when the run finishes."));
    else if (!st.report_exists) callouts.push(h("div", { class: "callout warn" }, "No report at ", h("code", {}, st.report), " yet; the index needs the run's final report."));
    if (!total) callouts.push(h("div", { class: "callout warn" }, "autodiann has not processed any raw files for this run yet."));
    if (c.unsupported) callouts.push(h("div", { class: "callout warn small" }, `${c.unsupported} file(s) are not .raw or .mzML and cannot be inspected.`));
    const failed = st.sources.filter((s) => s.state === "failed");
    for (const k of ["partition", "cpus", "mem", "time", "parallel"]) {
      resIn[k] = resIn[k] || h("input", { type: "text", class: "mono", value: res[k] || "", style: "width:8em" });
    }
    const needs = todo || !st.index || st.index_stale;
    put(cachePanel,
      h("div", { class: "row between", style: "margin-bottom:10px" },
        h("h2", { style: "margin:0" }, "Raw data cache"),
        h("div", { class: "row" },
          st.active ? h("button", { class: "danger small", onclick: cancel }, "Cancel jobs")
            : h("button", { class: needs ? "primary" : "", onclick: prepare, disabled: !st.report_exists || !total },
              todo ? `Convert ${todo} file${todo > 1 ? "s" : ""} and index` : !st.index || st.index_stale ? "Build index" : "Rebuild")),
      ),
      ...callouts,
      total ? h("div", { class: "stack", style: "margin-bottom:10px" },
        progressBar({ value: c.ok || 0, max: total }),
        h("div", { class: "small" }, `${c.ok || 0} of ${total} raw files converted`,
          c.stale ? ` · ${c.stale} changed since` : "", c.failed ? ` · ${c.failed} failed` : "",
          " · precursor index ", st.index ? (st.index_stale ? "out of date (report changed)" : "ready") : "not built")) : null,
      st.active ? h("div", { class: "small row" }, h("span", { class: "spinner" }),
        conv ? `Converting (job ${conv.id}): ${conv.running} running, ${conv.pending ? "more pending" : "none pending"}. ` : "",
        idx ? `Index job ${idx.id} ${idx.running ? "running" : "waiting"}.` : "") : null,
      failed.length ? h("details", { style: "margin-top:8px" }, h("summary", { class: "small" }, `${failed.length} failed conversion(s)`),
        h("table", { class: "files" }, failed.map((f) => h("tr", {}, h("td", { class: "fname" }, f.run), h("td", { class: "small" }, f.error))))) : null,
      h("details", { style: "margin-top:8px" }, h("summary", { class: "small" }, "Slurm settings"),
        h("div", { class: "fields", style: "margin-top:8px" },
          [["partition", "Partition"], ["cpus", "CPUs per file"], ["mem", "Memory per file"], ["time", "Time per file"], ["parallel", "Files at once"]]
            .map(([k, l]) => h("div", { class: "field" }, h("label", { class: "name" }, l), resIn[k]))),
        h("label", { class: "check small", style: "margin-top:8px" }, reconvert, "Reconvert files that are already cached"),
        h("div", { class: "muted small", style: "margin-top:6px" },
          "Each raw file is converted by one task of a Slurm array job (about 20 s for a 0.5 GB file), then one job indexes the report. ",
          "Lookups for one run read small slices of the cache on the login node; comparisons across runs run as a short srun job.")));
  };

  async function refresh() {
    if (S.conn.status !== "connected") return;
    const r = await attempt(() => api("GET", `/api/inspect/${id}`));
    if (!r || !current(rid)) return;
    const hadQc = st.qc, wasActive = st.active;
    st = r;
    drawCache();
    if ((!hadQc && st.qc) || (wasActive && !st.active)) loadQc();
    log.poll();
  }
  async function prepare() {
    const resources = Object.fromEntries(Object.entries(resIn).map(([k, el]) => [k, el.value.trim()]));
    const r = await attempt(() => api("POST", `/api/inspect/${id}/prepare`, { resources, reconvert: reconvert.checked }), "Prepare");
    if (!r) return;
    toast(r.converting ? `Converting ${r.converting} file(s) (job ${r.jobs.convert}); index job ${r.jobs.index}` : `Index job ${r.jobs.index} submitted`, "ok");
    log.reset();
    refresh();
  }
  async function cancel() {
    if (!confirm("Cancel the conversion and index jobs? Files already converted are kept.")) return;
    await attempt(() => api("POST", `/api/inspect/${id}/cancel`), "Cancel");
    refresh();
  }

  // -- run QC -----------------------------------------------------------------
  let qcRuns = [];
  let traceMode = "single";  // TIC/BPC of the selected run, or every run overlaid
  const sumBox = h("div");
  async function loadQc() {
    const qc = await attempt(() => api("GET", `/api/inspect/${id}/qc`));
    if (!qc || !current(rid) || !qc.runs) return;
    qcRuns = qc.runs.map((r) => r.run);
    const maxPrec = Math.max(...qc.runs.map((r) => r.precursors), 1);
    const traceBox = h("div");
    const traced = qc.runs.filter((r) => r.trace);
    let metric = "tic", sel = traced[0] || null;
    let tc = null, traceView = null;  // the drawn chart and its zoom, kept across redraws
    const seg = (opts, cur, set) => h("div", { class: "seg" }, opts.map(([k, l]) =>
      h("button", { class: `small${k === cur ? " on" : ""}`, onclick: () => { set(k); drawTrace(); } }, l)));
    const pickRun = (r) => {
      sel = r;
      qcPanel.querySelectorAll("tr[data-run]").forEach((x) => x.classList.toggle("sel", x.dataset.run === r.run));
      drawTrace();
    };
    const drawTrace = () => {
      if (!traced.length) { put(traceBox, h("div", { class: "muted small" }, "Convert the raw files to see chromatograms.")); return; }
      if (!sel || !sel.trace) sel = traced[0];
      const what = metric === "tic" ? "total ion current (MS1)" : "base peak (MS1)";
      const overlay = traceMode === "overlay";
      const series = (overlay ? traced : [sel]).map((r, i) => ({
        label: overlay ? r.run : metric.toUpperCase(), run: r,
        color: seriesColor(i), dash: i >= SERIES.length, x: r.trace.rt, y: r.trace[metric],
        bold: overlay && r === sel, width: overlay ? (r === sel ? 2.5 : 1.25) : 2,
      }));
      tc = chart({
        series, xlabel: "RT (min)", height: overlay ? 280 : 200,
        band: sum.st && sum.st.run === sel.run ? [sum.st.a, sum.st.b] : null,
        onRange: (a, b) => sum.load(sel.run, a, b),
        onView: (v) => { traceView = v; },
        onLegend: overlay ? (s) => pickRun(s.run) : null,
      });
      if (traceView) tc.setView(traceView);
      put(traceBox,
        h("div", { class: "row between" },
          h("div", { class: "small" }, ...(overlay ? [`${traced.length} runs · `, what, " · selected: ", h("b", {}, sel.run)] : [h("b", {}, sel.run), " · ", what])),
          h("div", { class: "row" },
            seg([["single", "Single"], ["overlay", "Overlay"]], traceMode, (m) => { traceMode = m; }),
            seg([["tic", "TIC"], ["bpc", "BPC"]], metric, (m) => { metric = m; }))),
        tc.el,
        h("div", { class: "muted small" }, "Drag to zoom, double-click to reset. Right-drag (or shift-drag) to sum the MS1 and MS2 spectra over an RT range",
          overlay ? " of the selected run (bold; click a run in the legend or the table to select it)." : "."));
    };
    const sum = summedSpectra(sumBox, () => drawTrace());
    const col = seriesColor(0);
    put(qcPanel, h("div", { class: "panel" },
      h("div", { class: "row between" }, h("h2", { style: "margin:0" }, "Run QC"),
        h("div", { class: "muted small" }, `${qc.precursors.toLocaleString()} precursors indexed · built ${fmtAgo(qc.built_at)}`)),
      h("div", { style: "overflow:auto;margin:8px 0 14px" }, h("table", { class: "data" },
        h("tr", {}, ["Run", "Precursors (1% FDR)", "Protein groups", "Peak width (s)", "Median |ΔRT| (min)", "Windows", "Cycle (s)", "TIC"].map((t) => h("th", {}, t))),
        qc.runs.map((r) => h("tr", { class: `clickable${r === sel ? " sel" : ""}`, "data-run": r.run, onclick: () => pickRun(r) },
          h("td", { class: "fname" }, r.run),
          h("td", {}, h("div", { class: "bar-cell" }, h("div", { class: "bar", style: `width:${(100 * r.precursors) / maxPrec}%` }), h("span", {}, r.precursors.toLocaleString()))),
          h("td", {}, r.protein_groups.toLocaleString()),
          h("td", {}, r.median_width_s ?? "—"),
          h("td", {}, r.median_abs_drt_min ?? "—"),
          h("td", {}, r.windows ? `${r.windows} (${r.window_mz[0]}–${r.window_mz[1]})` : r.raw_error ? h("span", { title: r.raw_error }, "error") : "—"),
          h("td", {}, r.cycle_s ?? "—"),
          h("td", {}, r.trace ? sparkline(r.trace.rt, r.trace.tic, col) : "—"))))),
      traceBox, sumBox));
    drawTrace();
  }

  // -- spectra summed over an RT range (right-drag on a TIC/BPC) ---------------
  function summedSpectra(box, onClose) {
    const self = { st: null };
    let seq = 0;
    box.replaceChildren();
    const sticks = (sp, title, extra) => chart(Object.assign({
      kind: "stick", xlabel: "m/z", height: 240, title,
      series: [{ label: "Summed", color: seriesColor(0), x: sp.mz, y: sp.intensity, width: 1 }],
      peakLabels: sp.mz.map((m, i) => ({ x: m, y: sp.intensity[i], text: m.toFixed(2) }))
        .sort((a, b) => b.y - a.y).slice(0, 40),
      describe: (n) => [`m/z ${n.x.toFixed(4)}`, `summed intensity ${fmtNum(n.y)}`],
    }, extra));
    const note = (sp, what) => sp.spectra
      ? `${sp.spectra} ${what} spectra summed in ${self.st.tol} ppm bins` + (sp.bins > sp.mz.length ? `; the ${sp.mz.length.toLocaleString()} most intense of ${sp.bins.toLocaleString()} peaks shown` : "")
      : `No ${what} spectra in this range.`;
    const wait = (text) => h("div", { class: "muted small", style: "margin-top:10px" }, h("span", { class: "spinner" }), " ", text);

    function draw() {
      const st = self.st;
      if (!st) { box.replaceChildren(); return; }
      const fmtRt = `${st.a.toFixed(2)}–${st.b.toFixed(2)} min`;
      const head = h("div", { class: "row between", style: "margin-top:14px" },
        h("h3", { style: "margin:0" }, "Summed spectra · ", h("span", { class: "fname" }, st.run), ` · ${fmtRt}`),
        h("button", { class: "link small", onclick: () => { self.st = null; seq++; draw(); onClose(); } }, "Close"));
      if (st.error && !st.ms1) { put(box, head, h("div", { class: "callout bad", style: "margin-top:8px" }, st.error)); return; }
      if (!st.ms1) { put(box, head, wait("Summing spectra…")); return; }
      const win = st.ms2 && st.ms2.window;
      const winLabel = (w) => `isolation window ${w[0].toFixed(1)}–${w[1].toFixed(1)}`;
      const inWin = (w) => showAt({ run: st.run, mz0: w[0], mz1: w[1], rt0: st.a, rt1: st.b, iso: 0, label: winLabel(w) });
      // Right-click snaps to the nearest peak; right-drag selects an m/z range.
      const picked = (c) => {
        if (c.range) return { lo: c.range[0], hi: c.range[1], text: `${c.range[0].toFixed(2)}–${c.range[1].toFixed(2)}` };
        const d = c.peak.x * st.tol * 1e-6;
        return { lo: c.peak.x - d, hi: c.peak.x + d, text: `${c.peak.x.toFixed(4)} ± ${st.tol} ppm` };
      };
      const mark = (key, r) => {
        st.hl = { [key]: [r.lo, r.hi] };
        if (key === "ms1") { if (ms1) ms1.setHl(st.hl.ms1); if (ms2c) ms2c.setHl(null); }
        else { if (ms1) ms1.setHl(null); if (ms2c) ms2c.setHl(st.hl.ms2); }
      };
      const unmark = () => { st.hl = null; if (ms1) ms1.setHl(null); if (ms2c) ms2c.setHl(null); };
      let ms2c = null;
      const ms1 = st.ms1.spectra ? sticks(st.ms1, "MS1", {
        band: win || null,
        onContext: (c) => {
          const r = picked(c);
          showAt({ run: st.run, mz0: r.lo, mz1: r.hi, rt0: st.a, rt1: st.b, iso: 2, label: `precursor m/z ${r.text}` }, unmark);
          mark("ms1", r);
        },
        onPick: (mz) => {
          const w = st.windows.find(([lo, hi]) => mz >= lo && mz <= hi);
          if (!w) { toast(`m/z ${mz.toFixed(2)} is outside every MS2 isolation window`, "warn"); return; }
          loadMs2(mz);
        },
      }) : null;
      const pick = h("select", { onchange: (e) => loadMs2(parseFloat(e.target.value)) },
        st.windows.map(([lo, hi]) => h("option", {
          value: (lo + hi) / 2, selected: win && Math.abs((lo + hi) / 2 - (win[0] + win[1]) / 2) < 0.01 || null,
        }, `${lo.toFixed(1)}–${hi.toFixed(1)}`)));
      let ms2;
      if (st.ms2Loading) ms2 = wait("Summing MS2 spectra…");
      else if (st.ms2Error) ms2 = h("div", { class: "callout bad" }, st.ms2Error);
      else if (!st.windows.length) ms2 = h("div", { class: "muted small" }, "This run has no MS2 spectra.");
      else if (st.ms2 && st.ms2.spectra) ms2 = h("div", {}, (ms2c = sticks(st.ms2, `MS2 · ${winLabel(win)}`, {
        onContext: (c) => {
          const r = picked(c);
          showAt({ run: st.run, mz0: win[0], mz1: win[1], fmz0: r.lo, fmz1: r.hi, rt0: st.a, rt1: st.b, iso: 0,
            label: `fragment m/z ${r.text} · ${winLabel(win)}` }, unmark);
          mark("ms2", r);
        },
      })).el,
        h("div", { class: "muted small" }, note(st.ms2, "MS2")));
      else ms2 = h("div", { class: "muted small" }, "No MS2 spectra for this window in this range.");
      if (st.hl && st.hl.ms1 && ms1) ms1.setHl(st.hl.ms1);
      if (st.hl && st.hl.ms2 && ms2c) ms2c.setHl(st.hl.ms2);
      put(box, head,
        ms1 ? ms1.el : null, h("div", { class: "muted small" }, note(st.ms1, "MS1"),
          st.windows.length ? ". Click a peak to show the MS2 window that isolates it (shaded)." : ".",
          " Right-click a peak (or right-drag over an m/z range) in either plot to list the precursors and protein groups below that could explain it:",
          " in MS1 by precursor m/z (or one of its first two 13C isotopes), in MS2 by a b/y fragment of a precursor isolated by that window."),
        st.windows.length ? h("div", { class: "row", style: "margin:12px 0 4px" }, h("span", { class: "small" }, "MS2 isolation window"), pick,
          win ? h("button", { class: "small", onclick: () => inWin(win) }, "Precursors in this window") : null) : null,
        ms2);
    }

    async function query(body) {
      return api("POST", `/api/inspect/${id}/query`, Object.assign({ op: "rtsum", run: self.st.run, rt0: self.st.a, rt1: self.st.b, tol: self.st.tol }, body));
    }
    self.load = async (run, a, b) => {
      const n = ++seq;
      self.st = { run, a, b, tol: tolDefault, windows: [] };
      draw();
      box.scrollIntoView({ block: "nearest", behavior: "smooth" });
      let r;
      try { r = await query({ levels: "12" }); } catch (e) { if (n === seq) { self.st.error = e.message; draw(); } return; }
      if (n !== seq || !current(rid)) return;
      Object.assign(self.st, { ms1: r.ms1, ms2: r.ms2 || null, windows: r.windows || [] });
      draw();
    };
    async function loadMs2(mz) {
      const n = ++seq, st = self.st;
      Object.assign(st, { ms2Loading: true, ms2Error: null });
      if (st.hl && st.hl.ms2) st.hl = null;
      draw();
      let r;
      try { r = await query({ levels: "2", mz }); } catch (e) { if (n === seq) { Object.assign(st, { ms2Loading: false, ms2Error: e.message }); draw(); } return; }
      if (n !== seq || !current(rid)) return;
      Object.assign(st, { ms2: r.ms2 || null, ms2Loading: false });
      draw();
    }
    return self;
  }

  // -- m/z + RT filter (right-click in the summed spectra) -------------------------
  // {run, mz0, mz1, rt0, rt1, iso, label}: restricts the protein and precursor
  // lists to what could explain that signal.
  let at = null;
  const atBody = () => (at ? { run: at.run, mz0: at.mz0, mz1: at.mz1, fmz0: at.fmz0, fmz1: at.fmz1, rt0: at.rt0, rt1: at.rt1, iso: at.iso } : null);
  const atChip = () => (at ? h("span", { class: "chip", title: at.iso ? `Also matches a precursor whose 13C isotope (up to M+${at.iso}) falls here` : null },
    h("b", {}, at.label), ` · ${at.run} · ${at.rt0.toFixed(2)}–${at.rt1.toFixed(2)} min`,
    h("button", { class: "chip-x", title: "Clear this filter", onclick: clearAt }, "×")) : null);
  function showAt(a, onClear) {
    if (at && at.onClear) at.onClear();
    at = Object.assign(a, { onClear });
    searchProteins();
    search();
    protPanel.scrollIntoView({ block: "start", behavior: "smooth" });
  }
  function clearAt() {
    if (at && at.onClear) at.onClear();
    at = null;
    searchProteins();
    search();
  }

  // -- protein groups -----------------------------------------------------------
  const COV_TIP = "Share of peptide bonds explained by a b or y ion matched in the MS2 spectrum nearest the apex";
  let prot = null;  // the selected protein group; restricts the precursor list
  const protTerm = h("input", { type: "search", style: "width:100%", placeholder: "Protein ID, name or gene (blank: most abundant)" });
  const protResults = h("div"), protDetail = h("div"), protFilter = h("div");
  const protSort = {}, protRunSort = {};
  protTerm.addEventListener("keydown", (e) => { if (e.key === "Enter") searchProteins(); });
  put(protPanel, h("div", { class: "row between" }, h("h2", {}, "Protein groups"), protFilter),
    h("div", { class: "row" }, h("div", { class: "grow" }, protTerm), h("button", { onclick: searchProteins }, "Search")),
    protResults, protDetail);

  let protSeq = 0;
  async function searchProteins() {
    const n = ++protSeq;
    put(protFilter, atChip());
    put(protResults, h("div", { class: "muted small", style: "margin-top:8px" }, h("span", { class: "spinner" }), " Searching…"));
    let r;
    try { r = await api("POST", `/api/inspect/${id}/query`, { op: "proteins", term: protTerm.value, at: atBody() }); }
    catch (e) { if (n === protSeq) put(protResults, h("div", { class: "callout bad", style: "margin-top:8px" }, e.message)); return; }
    if (!current(rid) || n !== protSeq) return;
    put(protResults,
      h("div", { class: "muted small", style: "margin:8px 0" }, r.total > r.rows.length ? `Showing ${r.rows.length} of ${r.total.toLocaleString()}` : `${r.total} match${r.total === 1 ? "" : "es"}`),
      r.rows.length ? dataTable({
        state: protSort, rows: r.rows, onPick: selectProtein, isSel: (g) => prot && g.id === prot.id,
        cols: [
          { key: "id", label: "Protein group", fmt: (g) => h("span", { class: "mono ellipsis", title: g.ids, style: "max-width:200px;display:inline-block" }, g.id || "(none)") },
          { key: "genes", label: "Genes", fmt: (g) => h("span", { class: "ellipsis", title: g.genes, style: "max-width:160px;display:inline-block" }, g.genes) },
          { key: "names", label: "Name", fmt: (g) => h("span", { class: "ellipsis", title: g.names, style: "max-width:180px;display:inline-block" }, g.names) },
          { key: "n_prec", label: "Precursors" },
          { key: "n_pep", label: "Peptides" },
          { key: "n_runs", label: "Runs", fmt: (g) => `${g.n_runs}/${r.runs.length}` },
          { key: "best_q", label: "PG q", title: "Best PG.Q.Value over runs", fmt: (g) => fmtQ(g.best_q) },
          { key: "global_q", label: "Global PG q", title: "Global.PG.Q.Value", fmt: (g) => fmtQ(g.global_q) },
          { key: "med_quant", label: "Quantity", title: "Median of PG.MaxLFQ over the runs it was quantified in", fmt: (g) => fmtNum(g.med_quant) || "—" },
          { key: "frag_cov", label: "Fragment coverage", title: `${COV_TIP}; mean over its precursors and runs`, fmt: (g) => covCell(g.frag_cov) },
        ],
      }) : null);
  }

  async function selectProtein(g) {
    prot = g;
    search();
    put(protDetail, h("div", { class: "muted small", style: "margin-top:10px" }, h("span", { class: "spinner" }), " Loading…"));
    let r;
    try { r = await api("POST", `/api/inspect/${id}/query`, { op: "protein", protein: g.id }); }
    catch (e) { put(protDetail, h("div", { class: "callout bad", style: "margin-top:10px" }, e.message)); return; }
    if (!current(rid) || prot !== g) return;
    const maxQ = Math.max(...r.runs.map((x) => x.quant || 0), 1);
    put(protDetail, h("div", { style: "margin-top:14px" },
      h("div", { class: "row between" },
        h("div", {}, h("h3", { style: "margin:0" }, h("span", { class: "mono" }, g.id), g.genes ? ` · ${g.genes}` : ""),
          h("div", { class: "muted small" }, g.names, g.ids !== g.id ? ` · ${g.ids}` : "",
            ` · ${g.n_prec} precursor${g.n_prec === 1 ? "" : "s"} of ${g.n_pep} peptide${g.n_pep === 1 ? "" : "s"}`)),
        h("button", { class: "small", onclick: clearProtein }, "Show all precursors")),
      h("div", { class: "muted small", style: "margin:6px 0" }, "Per run. The precursor list below shows only this protein group."),
      dataTable({
        state: protRunSort, rows: r.runs, maxHeight: 260,
        rowClass: (x) => (x.precursors ? "" : "dim"),
        cols: [
          { key: "run", label: "Run", fmt: (x) => h("span", { class: "fname" }, x.run) },
          { key: "q", label: "PG q", fmt: (x) => fmtQ(x.q) },
          { key: "quant", label: "Quantity", title: "PG.MaxLFQ",
            fmt: (x) => x.quant === null ? "—" : h("div", { class: "bar-cell" }, h("div", { class: "bar", style: `width:${(100 * x.quant) / maxQ}%` }), h("span", {}, fmtNum(x.quant))) },
          { key: "precursors", label: "Precursors", fmt: (x) => x.precursors || "—" },
          { key: "frag_cov", label: "Fragment coverage", title: `${COV_TIP}; mean over its precursors`, fmt: (x) => covCell(x.frag_cov) },
        ],
      })));
  }

  function clearProtein() {
    prot = null;
    protResults.querySelectorAll("tr.sel").forEach((x) => x.classList.remove("sel"));
    put(protDetail);
    search();
  }

  // -- precursor search ---------------------------------------------------------
  const term = h("input", { type: "search", style: "width:100%", placeholder: "Peptide sequence, gene or protein (blank: most intense)" });
  const filter = h("div"), results = h("div");
  const precSort = {};
  term.addEventListener("keydown", (e) => { if (e.key === "Enter") search(); });
  put(precPanel, h("div", { class: "row between" }, h("h2", {}, "Precursors"), filter),
    h("div", { class: "row" }, h("div", { class: "grow" }, term), h("button", { onclick: search }, "Search")),
    results);
  let searchRuns = [];
  let searchSeq = 0;
  async function search() {
    const g = prot, n = ++searchSeq, a = at;
    put(filter, h("div", { class: "row" }, atChip(), g ? h("span", { class: "chip" }, "Protein group ", h("b", { class: "mono" }, g.id || "(none)"), g.genes ? ` (${g.genes})` : "",
      h("button", { class: "chip-x", title: "Show all precursors", onclick: clearProtein }, "×")) : null));
    put(results, h("div", { class: "muted small", style: "margin-top:8px" }, h("span", { class: "spinner" }), " Searching…"));
    let r;
    try { r = await api("POST", `/api/inspect/${id}/query`, { op: "search", term: term.value, protein: g ? g.id : null, at: atBody() }); }
    catch (e) { if (n === searchSeq) put(results, h("div", { class: "callout bad", style: "margin-top:8px" }, e.message)); return; }
    if (!current(rid) || n !== searchSeq) return;
    searchRuns = r.runs;
    put(results,
      h("div", { class: "muted small", style: "margin:8px 0" }, r.total > r.rows.length ? `Showing ${r.rows.length} of ${r.total.toLocaleString()}` : `${r.total} match${r.total === 1 ? "" : "es"}`),
      r.rows.length ? dataTable({
        state: precSort, rows: r.rows, onPick: (p) => openPrecursor(p, a ? a.run : undefined), isSel: (p) => cur && cur.p.id === p.id,
        cols: [
          { key: "modseq", label: "Precursor", fmt: (p) => h("span", { class: "mono" }, p.modseq) },
          { key: "charge", label: "z" },
          { key: "mz", label: "m/z", fmt: (p) => p.mz.toFixed(4) },
          a && a.fmz0 !== undefined ? { key: "frags", label: "Fragments", title: "Its b/y ions at the selected MS2 m/z",
            val: (p) => (p.frags || []).length, fmt: (p) => h("span", { class: "mono" }, (p.frags || []).map(([l, m]) => `${l} ${m.toFixed(3)}`).join(", ")) } : null,
          a && a.fmz0 === undefined ? { key: "iso", label: "Isotope", title: "Which of its isotopes falls at the selected m/z", fmt: (p) => (p.iso ? `M+${p.iso}` : "M") } : null,
          a ? { key: "rt", label: `RT in ${a.run}`, title: "Apex RT (min) in the run the spectra were summed from", fmt: (p) => (p.rt ?? "—") } : null,
          g ? null : { key: "genes", label: "Genes", fmt: (p) => h("span", { class: "ellipsis", title: p.protein, style: "max-width:200px;display:inline-block" }, p.genes || p.protein) },
          { key: "n_runs", label: "Runs", fmt: (p) => `${p.n_runs}/${r.runs.length}` },
          { key: "best_q", label: "Best q", title: "Best Q.Value over runs", fmt: (p) => fmtQ(p.best_q) },
          { key: "global_q", label: "Global q", title: "Global.Q.Value", fmt: (p) => fmtQ(p.global_q) },
          { key: "med_quant", label: "Quantity", title: "Median Precursor.Quantity over the runs it was identified in", fmt: (p) => fmtNum(p.med_quant) || "—" },
          { key: "frag_cov", label: "Fragment coverage", title: `${COV_TIP}; mean over runs`, fmt: (p) => covCell(p.frag_cov) },
        ].filter(Boolean),
      }) : null);
  }

  // -- precursor detail ----------------------------------------------------------
  let cur = null;  // {p, run, tol}
  let precRuns = null;  // {id, rows}: the open precursor in every run
  const precRunSort = {};
  async function openPrecursor(p, runName) {
    const runs = qcRuns.length ? qcRuns : searchRuns;
    const fresh = !cur || cur.p.id !== p.id;
    cur = { p, run: runName || (cur && cur.run) || runs[0], tol: cur ? cur.tol : tolDefault };
    const runSel = h("select", {}, runs.map((r) => h("option", { value: r }, r)));
    runSel.value = cur.run;
    runSel.addEventListener("change", () => openPrecursor(p, runSel.value));
    const tolIn = h("input", { type: "number", value: cur.tol, min: 1, max: 100, step: 1, style: "width:5em" });
    tolIn.addEventListener("change", () => { cur.tol = parseFloat(tolIn.value) || tolDefault; openPrecursor(p, cur.run); });
    const runsBox = h("div");
    const body = h("div", {}, h("div", { class: "muted small" }, h("span", { class: "spinner" }), " Reading the raw data…"));
    const compareBox = h("div");
    put(detail, h("div", { class: "panel" },
      h("div", { class: "row between" },
        h("div", {}, h("h2", { style: "margin:0" }, h("span", { class: "mono" }, p.modseq), ` ${p.charge}+`),
          h("div", { class: "muted small" }, `m/z ${p.mz.toFixed(4)} · ${p.genes || ""} ${p.protein ? `(${p.protein})` : ""}`,
            ` · best q ${fmtQ(p.best_q)}`, p.global_q !== undefined ? ` · global q ${fmtQ(p.global_q)}` : "")),
        h("div", { class: "row" },
          h("label", { class: "small" }, "Run ", runSel),
          h("label", { class: "small" }, "Tolerance ", tolIn, " ppm"),
          h("button", { class: "small", onclick: () => compare(p, compareBox) }, "Compare across runs"))),
      runsBox, body, compareBox));
    if (fresh) detail.scrollIntoView({ behavior: "smooth", block: "start" });

    const drawRuns = () => {
      const maxQ = Math.max(...precRuns.rows.map((x) => x.quant || 0), 1);
      put(runsBox, h("details", { open: true, style: "margin:10px 0" },
        h("summary", { class: "small" }, `Identified in ${precRuns.rows.filter((x) => x.detected).length} of ${precRuns.rows.length} runs (click a run to open it)`),
        dataTable({
          state: precRunSort, rows: precRuns.rows, maxHeight: 240, onPick: (x) => openPrecursor(p, x.run),
          isSel: (x) => x.run === cur.run, rowClass: (x) => (x.detected ? "" : "dim"),
          cols: [
            { key: "run", label: "Run", fmt: (x) => h("span", { class: "fname" }, x.run) },
            { key: "rt", label: "RT (min)", fmt: (x) => (x.rt === null || x.rt === undefined ? "—" : x.rt.toFixed(2)) },
            { key: "width", label: "Peak (min)", val: (x) => (x.rt_stop ?? NaN) - (x.rt_start ?? NaN),
              fmt: (x) => (x.rt_start === null || x.rt_start === undefined || x.rt_stop === null ? "—" : `${x.rt_start.toFixed(2)}–${x.rt_stop.toFixed(2)}`) },
            { key: "q", label: "q", title: "Q.Value", fmt: (x) => fmtQ(x.q) },
            { key: "quant", label: "Quantity", title: "Precursor.Quantity",
              fmt: (x) => (x.quant === null || x.quant === undefined ? "—" : h("div", { class: "bar-cell" }, h("div", { class: "bar", style: `width:${(100 * x.quant) / maxQ}%` }), h("span", {}, fmtNum(x.quant)))) },
            { key: "norm", label: "Normalised", title: "Precursor.Normalised", fmt: (x) => fmtNum(x.norm) || "—" },
            { key: "frag_n", label: "Ions matched", title: "b/y ions matched in the MS2 spectrum nearest the apex", fmt: (x) => x.frag_n ?? "—" },
            { key: "frag_cov", label: "Fragment coverage", title: COV_TIP, fmt: (x) => covCell(x.frag_cov) },
          ],
        })));
    };
    if (precRuns && precRuns.id === p.id) drawRuns();
    else {
      put(runsBox, h("div", { class: "muted small", style: "margin:10px 0" }, h("span", { class: "spinner" }), " Loading identifications…"));
      api("POST", `/api/inspect/${id}/query`, { op: "precursor", precursor: p.id }).then((r) => {
        if (!current(rid) || cur.p.id !== p.id) return;
        precRuns = { id: p.id, rows: r.runs };
        drawRuns();
      }, (e) => put(runsBox, h("div", { class: "callout bad small" }, e.message)));
    }

    let x;
    try { x = await api("POST", `/api/inspect/${id}/query`, { op: "xic", precursor: p.id, run: cur.run, tol: cur.tol }); }
    catch (e) { put(body, h("div", { class: "callout bad" }, e.message)); return; }
    if (!current(rid) || cur.p.id !== p.id || cur.run !== x.run) return;
    if (!x.detected && x.observed_in.length && !runName) return openPrecursor(p, x.observed_in[0]);
    drawDetail(body, x);
  }

  function drawDetail(body, x) {
    const specBox = h("div"), fragBox = h("div"), fragChart = h("div");
    const ob = x.obs || {};
    const ions = x.fragments.series;
    const color = new Map(ions.map((s, i) => [s.label, seriesColor(i)]));
    const shown = new Set(ions.filter((s) => s.top).map((s) => s.label));
    const fragSort = { key: "area", dir: -1 };
    let spec = x.spectrum;
    const drawFragChart = () => put(fragChart, chart({
      title: "Fragment ions (MS2)", xlabel: "RT (min)", height: 240, band: [x.rt_start, x.rt_stop], mark: x.rt,
      series: ions.filter((s) => shown.has(s.label)).map((s) => ({ label: `${s.label} ${s.mz.toFixed(2)}`, color: color.get(s.label), x: x.fragments.rt, y: s.y })),
      onPick: async (rt) => {
        put(specBox, h("div", { class: "muted small" }, h("span", { class: "spinner" }), ` Spectrum at ${rt.toFixed(2)} min…`));
        const s = await attempt(() => api("POST", `/api/inspect/${id}/query`, { op: "spectrum", precursor: x.precursor.id, run: x.run, rt, tol: cur.tol }), "Spectrum");
        if (s && current(rid)) { spec = s; drawSpectrum(specBox, s); drawFragments(); }
      },
    }).el);
    const drawFragments = () => {
      const hit = new Map();
      for (const a of (spec && spec.annotations) || []) hit.set(a.label, { intensity: spec.intensity[a.peak], ppm: a.ppm });
      const maxA = Math.max(...ions.map((s) => s.area || 0), 1);
      put(fragBox, h("h3", { style: "margin-top:16px" }, "Fragments"),
        ladder(x.precursor.residues, (spec && spec.annotations) || []),
        h("div", { class: "muted small", style: "margin:6px 0" },
          spec ? `Matches: spectrum at ${spec.rt.toFixed(2)} min, within ${cur.tol} ppm. ` : "No spectrum in this window. ",
          "Area: XIC summed over the integrated peak. Shape: correlation with the summed top fragments. Click an ion to show or hide its trace."),
        dataTable({
          state: fragSort, rows: ions, maxHeight: 360, isSel: (s) => shown.has(s.label),
          onPick: (s) => { if (shown.has(s.label)) shown.delete(s.label); else shown.add(s.label); drawFragChart(); drawFragments(); },
          cols: [
            { key: "label", label: "Ion", val: (s) => `${s.type}${String(parseInt(s.label.slice(1), 10)).padStart(3, "0")}${s.label}`,
              fmt: (s) => h("span", { class: "row tight" }, h("i", { class: "sw", style: `background:${shown.has(s.label) ? color.get(s.label) : "transparent"}` }), h("b", {}, s.label)) },
            { key: "bond", label: "Bond", title: "Peptide bond broken, counted from the N-terminus" },
            { key: "mz", label: "m/z", fmt: (s) => s.mz.toFixed(4) },
            { key: "area", label: "Area", fmt: (s) => (s.area ? h("div", { class: "bar-cell narrow" }, h("div", { class: "bar", style: `width:${(100 * s.area) / maxA}%` }), h("span", {}, fmtNum(s.area))) : "—") },
            { key: "corr", label: "Shape", fmt: (s) => (s.corr === null ? "—" : s.corr.toFixed(2)) },
            { key: "spec_i", label: "Intensity", title: "Matched peak in the spectrum shown", val: (s) => (hit.get(s.label) || {}).intensity, fmt: (s) => (hit.has(s.label) ? fmtNum(hit.get(s.label).intensity) : "—") },
            { key: "ppm", label: "ppm", val: (s) => (hit.get(s.label) || {}).ppm, fmt: (s) => (hit.has(s.label) ? hit.get(s.label).ppm : "—") },
          ],
        }));
    };
    const ms1 = chart({
      title: "Precursor isotopes (MS1)", xlabel: "RT (min)", height: 180, band: [x.rt_start, x.rt_stop], mark: x.rt,
      series: x.ms1.series.map((s, i) => ({ label: `${s.label} ${s.mz.toFixed(3)}`, color: seriesColor(i), x: x.ms1.rt, y: s.y })),
    });
    put(body,
      !x.detected ? h("div", { class: "callout warn small" }, "Not identified in this run; showing the RT range where it was found in other runs.") : null,
      !shown.size ? h("div", { class: "callout warn small" }, "No fragment ions found in this RT range.") : null,
      h("div", { class: "muted small", style: "margin:6px 0" },
        `Isolation window ${x.window[0].toFixed(1)}–${x.window[1].toFixed(1)} · `,
        x.detected ? `RT ${x.rt.toFixed(2)} min (${x.rt_start.toFixed(2)}–${x.rt_stop.toFixed(2)}) · q ${fmtQ(ob.q)} · quantity ${fmtNum(ob.quant)}` : `expected near ${x.rt.toFixed(2)} min`,
        " · drag to zoom, double-click to reset, click a time for its spectrum"),
      h("div", { class: "chart-grid" }, fragChart, ms1.el),
      specBox, fragBox);
    drawFragChart();
    if (spec) drawSpectrum(specBox, spec);
    drawFragments();
  }

  function drawSpectrum(box, s) {
    const ann = new Map(s.annotations.map((a) => [a.peak, a]));
    const other = { x: [], y: [] }, b = { x: [], y: [] }, y = { x: [], y: [] };
    const idxOf = { other: [], b: [], y: [] };
    s.mz.forEach((m, i) => {
      const a = ann.get(i);
      const k = a ? a.type : "other";
      (k === "b" ? b : k === "y" ? y : other).x.push(m);
      (k === "b" ? b : k === "y" ? y : other).y.push(s.intensity[i]);
      idxOf[k].push(i);
    });
    const series = [
      { label: "Unmatched", color: cssVar("--idle"), x: other.x, y: other.y, width: 1, key: "other" },
      { label: "b ions", color: seriesColor(0), x: b.x, y: b.y, key: "b" },
      { label: "y ions", color: seriesColor(1), x: y.x, y: y.y, key: "y" },
    ];
    const c = chart({
      kind: "stick", title: `MS2 spectrum #${s.index} at ${s.rt.toFixed(2)} min (window ${s.window[0].toFixed(1)}–${s.window[1].toFixed(1)})`,
      xlabel: "m/z", height: 260, series,
      peakLabels: s.annotations.map((a) => ({ x: s.mz[a.peak], y: s.intensity[a.peak], text: a.label })),
      describe: (n) => {
        const i = idxOf[n.s.key][n.i];
        const a = ann.get(i);
        return [`m/z ${s.mz[i].toFixed(4)}`, `intensity ${fmtNum(s.intensity[i])}`, a ? `${a.label} (${a.ppm} ppm)` : "unmatched"];
      },
    });
    put(box, c.el, h("div", { class: "muted small" }, `${s.annotations.length} of ${s.mz.length} peaks match b/y ions within ${cur.tol} ppm`));
  }

  async function compare(p, box) {
    put(box, h("div", { class: "muted small", style: "margin-top:10px" }, h("span", { class: "spinner" }),
      " Extracting from every run as a short Slurm job (waits for a free node)…"));
    let r;
    try { r = await api("POST", `/api/inspect/${id}/query`, { op: "compare", precursor: p.id, tol: cur.tol }); }
    catch (e) { put(box, h("div", { class: "callout bad", style: "margin-top:10px" }, e.message)); return; }
    if (!current(rid) || cur.p.id !== p.id) return;
    put(box, h("h3", { style: "margin-top:16px" }, "Across runs"),
      h("div", { class: "muted small" }, `Sum of ${r.fragments.join(", ")} (chosen in ${r.reference}); shaded: the peak DIA-NN integrated. Click a run to open it.`),
      h("div", { class: "multiples" }, r.runs.map((x) => {
        if (x.missing || x.error) return h("div", { class: "multiple dim" }, h("div", { class: "fname small ellipsis" }, x.run), h("div", { class: "muted small" }, x.missing ? "not converted" : x.error));
        const c = chart({ series: [{ label: x.run, color: seriesColor(0), x: x.x, y: x.y }], band: x.detected ? [x.rt_start, x.rt_stop] : null, mark: x.rt, height: 120, legend: false });
        return h("div", { class: `multiple${x.detected ? "" : " dim"}`, onclick: (e) => { if (e.target.tagName !== "CANVAS") openPrecursor(p, x.run); } },
          h("div", { class: "row between" }, h("span", { class: "fname small ellipsis" }, x.run), h("span", { class: "muted small" }, x.detected ? `q ${fmtNum(x.obs.q)}` : "not identified")),
          c.el);
      })));
  }

  drawCache();
  if (st.qc) loadQc();
  log.poll();
  if (st.index && !st.active) { searchProteins(); search(); }
  every(8000, () => { if (st.active) refresh(); });
  every(60000, () => { if (!st.active) refresh(); });
}

// ---------------------------------------------------------------------------
// Settings
// ---------------------------------------------------------------------------

async function viewSettings(rid) {
  const view = $("#view");
  const st = S.state;
  const list = h("div");
  const form = h("div");

  const draw = () => {
    list.replaceChildren(st.profiles.length ? h("table", { class: "files" }, st.profiles.map((p) =>
      h("tr", {},
        h("td", {}, h("b", {}, p.name), p.name === st.active ? h("span", { class: "badge done", style: "margin-left:8px" }, "active") : null),
        h("td", { class: "fname" }, p.target),
        h("td", { class: "fname muted" }, p.autodiann_dir),
        h("td", { class: "act" },
          p.name !== st.active ? h("button", { class: "small", onclick: () => use(p.name) }, "Use") : null, " ",
          h("button", { class: "small", onclick: () => edit(p) }, "Edit"), " ",
          h("button", { class: "small danger", onclick: () => del(p.name) }, "Delete")))))
      : h("p", { class: "muted" }, "No cluster set up yet. Add one below."));
  };

  const use = async (name) => {
    await attempt(() => api("POST", "/api/active", { name }));
    S.schema = null;
    await loadState(); pollConn(); viewSettings(rid);
  };
  const del = async (name) => {
    if (!confirm(`Delete the profile ${name}? Runs registered under it stay hidden until a profile with that name is added again.`)) return;
    await attempt(() => api("DELETE", `/api/profiles/${encodeURIComponent(name)}`));
    await loadState(); pollConn(); viewSettings(rid);
  };

  const edit = (p) => {
    const name = h("input", { type: "text", value: p ? p.name : (st.profiles.length ? "" : "cluster"), placeholder: "e.g. semc" });
    const target = h("input", { type: "text", class: "mono", value: p ? p.target : "", placeholder: "user@login-node or an alias from ~/.ssh/config", list: "ssh-hosts" });
    const dir = h("input", { type: "text", class: "mono", value: p ? p.autodiann_dir : "", placeholder: "/path/to/autodiann on the cluster" });
    const pioDir = h("input", { type: "text", class: "mono", value: p ? p.proteomeio_dir || "" : "", placeholder: "/path/to/proteomeio on the cluster (optional)" });
    const pioEnv = h("input", { type: "text", class: "mono", value: p ? p.omics_env || "omics" : "omics" });
    const inspEnv = h("input", { type: "text", class: "mono", value: p ? p.inspect_env || "alphaviz" : "alphaviz" });
    const out = h("div");
    const save = async (test) => {
      const res = await attempt(() => api("POST", "/api/profiles", {
        name: name.value, target: target.value, autodiann_dir: dir.value, old_name: p ? p.name : null,
        proteomeio_dir: pioDir.value, omics_env: pioEnv.value, inspect_env: inspEnv.value,
      }), "Save");
      if (!res) return;
      S.state = res;
      S.schema = null;
      await loadState();
      draw();
      if (!test) { toast("Saved", "ok"); return; }
      // Make it active so test checks this profile.
      if (S.state.active !== name.value) await api("POST", "/api/active", { name: name.value });
      await loadState();
      out.replaceChildren(h("div", { class: "muted" }, h("span", { class: "spinner" }), " Connecting… if a password or two-factor prompt is needed, it appears in the terminal running autodiann-ui."));
      let c = await attempt(() => api("POST", "/api/connect"), "Connect");
      for (let i = 0; c && c.status === "connecting" && i < 300; i++) {
        await new Promise((r) => setTimeout(r, 1000));
        c = await attempt(() => api("GET", "/api/connection"));
      }
      pollConn();
      if (!c || c.status !== "connected") {
        out.replaceChildren(h("div", { class: "callout bad" }, "Could not connect. ", c && c.message ? c.message : ""));
        return;
      }
      const chk = await attempt(() => api("POST", "/api/check"), "Check");
      if (!chk) { out.replaceChildren(); return; }
      out.replaceChildren(chk.problems.length
        ? h("div", { class: "callout bad" }, h("b", {}, "Connected, but:"), h("ul", {}, chk.problems.map((x) => h("li", {}, x))))
        : h("div", { class: "callout ok" }, `Connected as ${chk.user}. autodiann and Slurm found.`));
    };
    form.replaceChildren(h("div", { class: "panel" },
      h("h2", {}, p ? `Edit ${p.name}` : "Add a cluster"),
      h("div", { class: "fields" },
        h("div", { class: "field" }, h("label", { class: "name" }, "Name"), name),
        h("div", { class: "field" }, h("label", { class: "name" }, "SSH host"), target,
          h("div", { class: "help" }, "As you would type after ssh. Hosts from ~/.ssh/config are suggested.")),
        h("div", { class: "field wide" }, h("label", { class: "name" }, "autodiann directory on the cluster"), dir,
          h("div", { class: "help" }, "The directory containing autodiann.sh and conf_schema.py.")),
        h("div", { class: "field wide" }, h("label", { class: "name" }, "proteomeio directory on the cluster"), pioDir,
          h("div", { class: "help" }, "For the Analysis tab: the folder containing process.py.")),
        h("div", { class: "field" }, h("label", { class: "name" }, "Conda env for proteomeio"), pioEnv,
          h("div", { class: "help" }, "Env name or path; needs python with pyarrow, R with limpa and clusterProfiler.")),
        h("div", { class: "field" }, h("label", { class: "name" }, "Conda env for raw-data inspection"), inspEnv,
          h("div", { class: "help" }, "Env name or path with alpharaw, h5py and pyarrow (and the .NET runtime for Thermo .raw)."))),
      h("datalist", { id: "ssh-hosts" }, st.ssh_hosts.map((x) => h("option", { value: x }))),
      h("div", { class: "row", style: "margin-top:14px" },
        h("button", { class: "primary", onclick: () => save(true) }, "Save & test connection"),
        h("button", { onclick: () => save(false) }, "Save"),
        p ? h("button", { class: "link", onclick: () => form.replaceChildren() }, "Close") : null),
      out));
  };

  const dlDir = h("input", { type: "text", class: "mono", value: st.download_dir });
  view.replaceChildren(
    h("div", { class: "page-head" }, h("h1", {}, "Settings")),
    h("div", { class: "panel" },
      h("div", { class: "row between", style: "margin-bottom:8px" }, h("h2", { style: "margin:0" }, "Clusters"),
        h("button", { class: "small", onclick: () => edit(null) }, "Add cluster")),
      list,
      h("p", { class: "muted small" },
        "autodiann-ui uses your normal ssh setup (~/.ssh/config, keys, agent). If the cluster asks for a password or two-factor code, ",
        "the prompt appears in the terminal where autodiann-ui is running; you log in once per session.")),
    form,
    h("div", { class: "panel" }, h("h2", {}, "Downloads"),
      h("div", { class: "row" }, h("div", { class: "grow" }, dlDir),
        h("button", { onclick: async () => {
          const r = await attempt(() => api("POST", "/api/settings", { download_dir: dlDir.value }), "Save");
          if (r) { S.state = r; toast("Saved", "ok"); }
        } }, "Save")),
      h("div", { class: "muted small", style: "margin-top:6px" }, "Results are copied into a subfolder per run.")));
  draw();
  if (!st.profiles.length) edit(null);
}

// ---------------------------------------------------------------------------
// Modal + remote path picker
// ---------------------------------------------------------------------------

function modal(title, body, buttons) {
  const bg = h("div", { class: "modal-bg" });
  const close = () => { bg.remove(); document.removeEventListener("keydown", onKey); };
  const onKey = (e) => { if (e.key === "Escape") close(); };
  document.addEventListener("keydown", onKey);
  bg.addEventListener("mousedown", (e) => { if (e.target === bg) close(); });
  bg.append(h("div", { class: "modal" }, h("header", {}, title), h("div", { class: "body" }, body),
    h("footer", {}, buttons)));
  $("#modal-root").append(bg);
  return { close };
}

// Resolves to the chosen absolute path, or null.
function pickPath({ title, mode, start }) {
  return new Promise((resolve) => {
    const pathInput = h("input", { type: "text", class: "mono" });
    const hidden = h("input", { type: "checkbox" });
    const listEl = h("div", { class: "picker-list" });
    const status = h("div", { class: "muted small", style: "margin-top:6px" });
    let cwd = "", selected = null, entries = [];
    let done = false;
    const finish = (v) => { if (!done) { done = true; m.close(); resolve(v); } };

    const draw = () => {
      const shown = entries.filter((e) => hidden.checked || !e.name.startsWith("."));
      listEl.replaceChildren(...shown.map((e) => {
        const isDir = e.type === "dir";
        const usable = isDir || mode === "file";
        const full = `${cwd === "/" ? "" : cwd}/${e.name}`;
        const it = h("div", { class: `item${usable ? "" : " dim"}${selected === full ? " sel" : ""}` },
          h("span", {}, isDir ? "📁" : "📄"), h("span", {}, e.name),
          h("span", { class: "sz" }, isDir ? "" : fmtBytes(e.size)));
        if (usable) {
          // Update the highlight in place: re-rendering here would replace
          // this element between the two clicks and swallow the dblclick.
          it.addEventListener("click", () => {
            selected = isDir ? (mode === "dir" ? full : null) : full;
            status.textContent = selected || "";
            listEl.querySelectorAll(".item.sel").forEach((x) => x.classList.remove("sel"));
            if (selected === full) it.classList.add("sel");
          });
          it.addEventListener("dblclick", () => (isDir ? go(full) : finish(full)));
        }
        return it;
      }));
      if (!shown.length) listEl.append(h("div", { class: "item dim" }, "(empty)"));
    };
    const go = async (p) => {
      listEl.replaceChildren(h("div", { class: "item dim" }, h("span", { class: "spinner" }), " Loading…"));
      let res;
      try { res = await api("GET", `/api/ls?${new URLSearchParams({ path: p })}`); }
      catch (e) { listEl.replaceChildren(h("div", { class: "item dim" }, e.message)); return; }
      if (res.error) { listEl.replaceChildren(h("div", { class: "item dim" }, `${res.path}: ${res.error}`)); pathInput.value = res.path; return; }
      cwd = res.path; pathInput.value = cwd; entries = res.entries; selected = mode === "dir" ? cwd : null;
      status.textContent = selected || "";
      draw();
    };
    async function newFolder() {
      if (!cwd) return;
      const name = (prompt(`New folder in ${cwd}:`) || "").trim().replace(/^\/+|\/+$/g, "");
      if (!name) return;
      if (name === "." || name === ".." || name.split("/").includes("..")) { toast("Not a valid folder name", "bad"); return; }
      const res = await attempt(() => api("POST", "/api/mkdir", { path: `${cwd === "/" ? "" : cwd}/${name}` }), "New folder");
      if (res) await go(res.path);
    }
    pathInput.addEventListener("keydown", (e) => { if (e.key === "Enter") go(pathInput.value.trim() || "~"); });
    hidden.addEventListener("change", draw);

    const body = h("div", {},
      h("div", { class: "row" },
        h("button", { class: "small", onclick: () => go(cwd.replace(/\/[^/]+\/?$/, "") || "/") }, "↑ Up"),
        h("button", { class: "small", onclick: () => go("~") }, "Home"),
        h("button", { class: "small", onclick: newFolder, title: "Create a folder here" }, "New folder"),
        h("div", { class: "grow" }, pathInput),
        h("label", { class: "check small" }, hidden, "hidden")),
      listEl, status);
    const m = modal(title, body, [
      h("button", { onclick: () => finish(null) }, "Cancel"),
      h("button", { class: "primary", onclick: () => {
        if (selected) finish(selected);
        else toast(mode === "file" ? "Select a file" : "Select a folder", "bad");
      } }, mode === "dir" ? "Use this folder" : "Open"),
    ]);
    go(start || "~");
  });
}

// ---------------------------------------------------------------------------
// Start
// ---------------------------------------------------------------------------

(async function main() {
  try { await loadState(); }
  catch (e) {
    if (e.code === "bad_token") showTokenHelp();
    else $("#view").textContent = `Could not reach the autodiann-ui server: ${e.message}`;
    return;
  }
  await pollConn();
  render();
  setInterval(pollConn, 5000);
})();
