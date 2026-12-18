// autodiann-ui: the Analysis tab (proteomeio). Loaded before app.js, whose
// helpers (h, put, api, attempt, modal, pickPath, logViewer, ...) it uses at
// call time only.
"use strict";

// ---------------------------------------------------------------------------
// Analyses
// ---------------------------------------------------------------------------
// An analysis is a tree of proteomeio steps (proteomeio/options.py): a node is
// one step with its parameters; a node's children continue from it, and two
// children are two branches (the same data treated two ways). Plots hang off
// a data node and never branch. Each node's outputs are keyed by its
// parameters and what it reads, so the cluster reports every node as current,
// stale (made with other settings or inputs), not run, running or failed.
//
// The workspace shows the tree as a flowchart (left); selecting a node opens
// its parameters (middle) and its output (right). Edits change a local draft;
// Save writes it, Run saves and submits a Slurm job for the nodes asked for
// and anything they read that is not current.

async function getPioSpec(reload) {
  if (!S.pioSpec || reload) S.pioSpec = await api("GET", `/api/pio/spec${reload ? "?reload=1" : ""}`);
  return S.pioSpec;
}

// ---------------------------------------------------------------------------
// Raw files of a live run: how far each has got (GET /api/runs/<id>/files)
// ---------------------------------------------------------------------------
// [short label, description]; "now" states share their target's colour and pulse.
const FILE_STATE = {
  collecting: ["Acquiring", "Still being written or copied (not stable yet)"],
  stable: ["Waiting for DIA-NN", "Complete; waiting for DIA-NN's next batch"],
  searching: ["DIA-NN searching now", "In the DIA-NN batch running now"],
  processed: ["Searched", "Searched by DIA-NN; not in the interim report yet"],
  reporting: ["Updating report now", "Being added to the interim report now"],
  in_report: ["In interim report", "In the interim report; not analysed yet"],
  analysing: ["Analysing now", "In the report the analysis job is working on now"],
  analysed: ["Analysed", "Included in the analysis's last finished run"],
  qc: ["QC run", "A blank or standard: searched for QC only, kept out of the reports (see the run's QC panel)"],
};
const FILE_STATE_ORDER = ["analysed", "analysing", "in_report", "reporting", "processed", "searching", "stable", "collecting", "qc"];

// A narrow panel listing a run's raw files, colour-coded by state. Refreshes
// itself (every 15 s while the run or analysis is going, else every minute);
// onData(data) is called with each response.
function runFilesPanel(runId, analysisId, rid, onData) {
  const el = h("section", { class: "ws-col ws-files", "aria-label": "Raw files" });
  let data = null, err = "", last = 0, busy = false;
  const going = () => !!(data && (data.run.active || (data.analysis && ["queued", "running"].includes(data.analysis.state))));

  function draw() {
    const head = h("div", { class: "ws-col-head" }, h("span", {}, "Raw files"),
      data ? h("span", { class: "muted small" }, `${data.files.length}${data.run.expected ? ` of ${data.run.expected}` : ""}`) : null);
    if (!data) {
      put(el, head, err ? h("div", { class: "callout bad small" }, err)
        : h("div", { class: "muted small" }, h("span", { class: "spinner" }), " Loading…"));
      return;
    }
    const c = data.counts, r = data.run, a = data.analysis;
    const legend = h("div", { class: "fs-legend" }, FILE_STATE_ORDER.filter((s) => c[s]).map((s) =>
      h("div", { class: `fs-row fs-${s}`, title: FILE_STATE[s][1] }, h("span", { class: "fs-dot" }),
        h("span", { class: "grow" }, FILE_STATE[s][0]), h("span", { class: "muted" }, String(c[s])))));
    const lines = [];
    if (r.active) lines.push(h("div", {}, h("b", {}, "DIA-NN: "), r.step || "between steps"));
    else lines.push(h("div", {}, h("b", {}, "Run: "), r.state || "unknown", r.phase ? ` (${r.phase.toLowerCase()})` : ""));
    const i = r.interim || {};
    lines.push(h("div", {}, h("b", {}, "Interim report: "), data.interim_report
      ? `${i.files || "?"} files${i.updated_at ? `, ${fmtAgo(i.updated_at)}` : ""}` +
        (i.state === "running" ? `; updating${i.pending_files ? ` to ${i.pending_files}` : ""}`
          : i.state === "queued" ? "; update queued" : i.state === "failed" ? " (last update failed)" : "")
      : i.state === "running" ? "being made" : i.state === "queued" ? "queued" : "not made yet"));
    if (a) lines.push(h("div", {}, h("b", {}, "Analysis: "), a.state || "not run yet"));
    put(el, head,
      h("div", { class: "fs-status small" }, lines),
      legend,
      !data.files.length ? h("div", { class: "muted small" }, "No raw files seen yet.") : null,
      h("ul", { class: "fs-list" }, data.files.map((f) =>
        h("li", { class: `fs-row fs-${f.state}`, title: `${f.path}\n${FILE_STATE[f.state][1]}` },
          h("span", { class: "fs-dot" }), h("span", { class: "fs-name mono" }, f.name)))),
      data.stable_known ? null : h("div", { class: "muted small", style: "margin-top:8px" },
        "This run's autodiann does not record which files are stable; unprocessed files are shown as waiting."),
      err ? h("div", { class: "callout warn small", style: "margin-top:8px" }, err) : null);
  }

  async function load() {
    if (busy || S.conn.status !== "connected") return;
    busy = true;
    try {
      const q = analysisId ? `?${new URLSearchParams({ analysis: analysisId })}` : "";
      data = await api("GET", `/api/runs/${runId}/files${q}`);
      err = "";
      if (onData) onData(data);
    } catch (e) {
      err = e.message;
    } finally {
      busy = false;
      last = Date.now();
    }
    if (current(rid)) draw();
  }
  draw();
  load();
  every(15000, () => { if (current(rid) && (going() || Date.now() - last > 60000)) load(); });
  return { el, load };
}

const fileUrl = (path, v) =>`/api/file?${new URLSearchParams({ path, token: S.token, ...(v ? { v } : {}) })}`;

const NODE_STATE = {
  current: ["Current", "done"], stale: ["Stale", "terminated"], missing: ["Not run", ""],
  running: ["Running", "running"], failed: ["Failed", "failed"], interrupted: ["Interrupted", "failed"],
  blocked: ["Blocked", "failed"], invalid: ["Problem", "failed"], skipped: ["Skipped", ""],
  "n/a": ["Not applicable", ""], edited: ["Edited", "queued"], affected: ["Will rerun", "queued"],
  new: ["New", "queued"],
};
const nodeBadge = (state, extra) => h("span", { class: `badge ${(NODE_STATE[state] || [])[1] || ""}${extra ? ` ${extra}` : ""}` },
  (NODE_STATE[state] || [state])[0]);

// Where an analysis is, in one line (lists).
function pioSummary(st) {
  const on = ((st && st.nodes) || []).filter((s) => !["skipped", "n/a"].includes(s.state) && !s.step.startsWith("plot_"));
  if (!on.length) return (st && st.stage_error) || "—";
  const running = on.find((s) => s.state === "running");
  if (running && st.active) return `Running: ${running.step.replace(/_/g, " ")}`;
  const failed = on.filter((s) => s.state === "failed");
  if (failed.length) return `${failed.length} step${failed.length > 1 ? "s" : ""} failed`;
  return `${on.filter((s) => s.state === "current").length} / ${on.length} steps current`;
}

async function viewAnalyses(rid) {
  const view = $("#view");
  const list = h("div", { class: "runs" });
  view.replaceChildren(
    h("div", { class: "page-head" },
      h("div", {}, h("h1", {}, "Analysis"),
        h("div", { class: "sub muted" }, "proteomeio on DIA-NN reports: a tree of steps, run as Slurm jobs or on this computer.")),
      h("div", { class: "row" },
        h("button", { onclick: openAnalysisFolder }, "Open analysis folder…"),
        h("button", { onclick: openLocalAnalysisFolder, title: "An analysis that runs on this computer" }, "Open local folder…"),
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
        h("div", { class: "grow" }, h("div", { class: "name ellipsis" }, a.name,
          a.kind === "live" ? h("span", { class: "muted small", title: "Follows the run's interim report while it goes" }, " · live") : null,
          a.where === "local" ? h("span", { class: "muted small", title: "Runs on this computer, on a copy of the report" }, " · this computer") : null),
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

async function openLocalAnalysisFolder() {
  const dir = (prompt("Path of the analysis folder on this computer (contains analysis.json):") || "").trim();
  if (!dir) return;
  const a = await attempt(() => api("POST", "/api/pio/load", { out_dir: dir, where: "local" }), "Open");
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

// opts (all optional): item {kind, column} with pick (a makePick selection)
// and from (the node the table belongs to): rows get a checkbox feeding the
// selection; bar(): the selection bar shown under the table; sortAbs: a
// column sorted by absolute value, largest first (loadings).
function showTable(title, path, v, onDownload, opts = {}) {
  const body = h("div", { class: "muted" }, h("span", { class: "spinner" }), " Loading…");
  const m = modal(title, h("div", {}, body, opts.bar ? opts.bar() : null), [
    onDownload ? h("button", { onclick: () => onDownload(path) }, "Download") : null,
    h("a", { class: "btn", href: fileUrl(path, v), target: "_blank" }, "Open raw"),
    h("button", { onclick: () => m.close() }, "Close")]);
  $("#modal-root").lastChild.querySelector(".modal").style.width = "min(1100px, 100%)";
  fetchTable(path, v).then((rows) => {
    const cap = 3000;
    let cols = Object.keys(rows[0] || {}).map((k) => ({ key: k, label: k, fmt: (r) => fmtCell(r[k]) ?? "—" }));
    if (opts.sortAbs) cols = cols.map((c) => (c.key !== opts.sortAbs ? c
      : { ...c, label: `|${c.key}|`, title: "Sorted by absolute value", val: (r) => (typeof r[c.key] === "number" ? Math.abs(r[c.key]) : r[c.key]) }));
    const it = opts.item && opts.pick && rows.length && opts.item.column in rows[0] ? opts.item : null;
    const pick = opts.pick;
    const idOf = (r) => String(r[it.column]);
    const labelOf = (r) => (it.kind === "protein" && r.Genes ? String(r.Genes) : null);
    let tableEl = null;
    const sync = () => tableEl && tableEl.querySelectorAll("input[data-pick]").forEach((x) => { x.checked = pick.has(it.kind, x.dataset.pick); });
    if (it) {
      cols.unshift({ key: "__pick", label: "", title: `Select ${kindName(it.kind, 2)}`,
        fmt: (r) => h("input", { type: "checkbox", "data-pick": idOf(r), checked: pick.has(it.kind, idOf(r)),
          "aria-label": `Select ${idOf(r)}`, onclick: (e) => e.stopPropagation(),
          onchange: () => pick.toggle(it.kind, [[idOf(r), labelOf(r)]], opts.from) }) });
      const off = pick.on(() => { if (!body.isConnected) { off(); return; } sync(); });
    }
    // Protein tables: the accessions link to UniProt and a row opens the protein panel.
    const pcol = !rows.length ? null : opts.item && opts.item.kind === "protein" && opts.item.column in rows[0] ? opts.item.column
      : PROTEIN_COLS.find((k) => k in rows[0]) || null;
    if (pcol) cols = cols.map((c) => (c.key !== pcol ? c : { ...c, fmt: (r) => accessionLinks(r[pcol]) }));
    const shown = rows.slice(0, cap);
    const byId = new Map(it ? shown.map((r) => [idOf(r), r]) : []);
    const firstN = h("input", { type: "number", min: 1, value: 20, style: "width:70px" });
    const tc = rows.length ? termCols(rows[0]) : {};
    const nGo = tc.id ? rows.filter((r) => isGoId(r[tc.id])).length : 0;
    tableEl = shown.length ? dataTable({ cols, rows: shown, maxHeight: 520, state: opts.sortAbs ? { key: opts.sortAbs, dir: -1 } : {},
      rowAttrs: tc.id ? (r) => ({ "data-term": String(r[tc.id] ?? "") }) : null,
      onPick: pcol && opts.onProtein ? (r) => opts.onProtein(r, pcol) : null }) : null;
    const pickFirst = (n) => {
      const ids = [...tableEl.querySelectorAll("input[data-pick]")].slice(0, n).map((x) => x.dataset.pick);
      pick.add(it.kind, ids.map((id) => [id, labelOf(byId.get(id))]), opts.from);
    };
    // Other views of the table: how GO terms nest; terms with their proteins;
    // a STRING network. Each {v, label, el, draw}, drawn when first shown.
    const views = [];
    const showRow = (attr, id) => {
      setView("table");
      const tr = tableEl.querySelector(`tr[${attr}="${CSS.escape(id)}"]`);
      if (!tr) return;
      tableEl.querySelectorAll("tr.sel").forEach((x) => x.classList.remove("sel"));
      tr.classList.add("sel");
      tr.scrollIntoView({ block: "center" });
    };
    const termsOf = () => rows.map((r) => ({ id: String(r[tc.id] ?? ""), name: tc.name ? String(r[tc.name] ?? "") : "", p: tc.p ? r[tc.p] : null,
      side: termSide(path, r), genes: tc.genes ? String(r[tc.genes] ?? "").split(/[\/,;]\s*/).map((g) => g.trim()).filter(Boolean) : [] }));
    if (tableEl && nGo >= 2) {
      const n = h("input", { type: "number", min: 2, max: 300, value: Math.min(60, nGo), style: "width:64px", title: "How many terms, most significant first" });
      const holder = h("div", {});
      const draw = () => put(holder, goTreePanel(termsOf().map((t) => ({ ...t, n: t.genes.length })),
        { max: Math.max(2, Math.min(300, +n.value || 60)), onPick: (id) => showRow("data-term", id) }));
      n.onchange = draw;
      views.push({ v: "tree", label: "GO tree", draw,
        el: h("div", {}, h("div", { class: "row small muted", style: "margin-bottom:4px" }, "Most significant", n, `of ${nGo} GO terms · click a term for its row`), holder) });
    }
    if (tableEl && tc.id && tc.genes) {
      const n = h("input", { type: "number", min: 1, max: 40, value: Math.min(8, rows.length), style: "width:56px", title: "How many terms, most significant first" });
      const holder = h("div", {});
      const draw = () => termNetwork(holder, termsOf(), path, v, { max: Math.max(1, Math.min(40, +n.value || 8)),
        onTerm: (id) => showRow("data-term", id), onProtein: opts.onProtein });
      n.onchange = draw;
      views.push({ v: "net", label: "Network", draw,
        el: h("div", {}, h("div", { class: "row small muted", style: "margin-bottom:4px" }, "Most significant", n, "terms with their proteins"), holder) });
    }
    const sm = /(^|\/)string_(.+)_(nodes|edges)\.tsv$/.exec(path);
    if (tableEl && sm) {
      const holder = h("div", {});
      views.push({ v: "net", label: "Network", el: holder,
        draw: () => stringNetwork(holder, path.replace(/_(nodes|edges)\.tsv$/, ""), v, { onProtein: opts.onProtein }) });
    }
    for (const x of views) x.el.hidden = true;
    const seg = views.length ? h("div", { class: "seg small", role: "group", "aria-label": "View" }) : null;
    function setView(name) {
      if (!seg) return;
      for (const x of views) {
        if (x.v === name && !x.drawn) { x.drawn = true; x.draw(); }
        x.el.hidden = x.v !== name;
      }
      tableEl.hidden = name !== "table";
      seg.querySelectorAll("button").forEach((b) => b.classList.toggle("on", b.dataset.v === name));
    }
    if (seg) for (const [name, label] of [["table", "Table"], ...views.map((x) => [x.v, x.label])])
      seg.append(h("button", { type: "button", "data-v": name, class: name === "table" ? "on" : null, onclick: () => setView(name) }, label));
    body.className = "";
    body.replaceChildren(
      h("div", { class: "row between small", style: "margin-bottom:6px" },
        h("span", { class: "muted" }, seg, seg ? " " : null, `${rows.length} rows${rows.length > cap ? ` (showing ${cap})` : ""}`,
          pcol && opts.onProtein ? " · click a row for the protein's details" : ""),
        it && tableEl ? h("span", { class: "row small" }, `Select the first`, firstN,
          h("button", { class: "small", onclick: () => pickFirst(Math.max(1, +firstN.value || 20)) }, `${kindName(it.kind, 2)} shown`),
          h("button", { class: "small", onclick: () => pickFirst(shown.length) }, `All ${shown.length}`)) : null),
      tableEl || h("div", { class: "muted" }, "Empty table."), ...views.map((x) => x.el));
  }).catch((e) => body.replaceChildren(h("div", { class: "callout bad" }, e.message)));
}

// -- proteins: UniProt links ---------------------------------------------------

// Columns naming a protein group, for tables that do not say which.
const PROTEIN_COLS = ["Protein.Group", "Protein.Ids", "protein_group", "protein"];
const UNIPROT_ACC = /^(?:[OPQ][0-9][A-Z0-9]{3}[0-9]|[A-NR-Z][0-9](?:[A-Z][A-Z0-9]{2}[0-9]){1,2})(?:-\d+)?$/;

// The UniProt accessions of a protein group ("P1;P2", "sp|P1|X_HUMAN", a source
// prefix "yeast:P1"), each [shown token, accession or null].
function accessionsOf(group) {
  return String(group ?? "").split(";").map((x) => x.trim()).filter(Boolean).map((tok) => {
    const acc = tok.split(/[|:]/).find((p) => UNIPROT_ACC.test(p)) || null;
    return [tok, acc];
  });
}
const fmtP = (v) => (v === null || v === undefined || v === "" ? "—" : v > 0 && v < 1e-3 ? v.toExponential(1) : String(+(+v).toPrecision(2)));
const uniprotUrl = (acc) => `https://www.uniprot.org/uniprotkb/${encodeURIComponent(acc.replace(/-\d+$/, ""))}/entry`;

// A protein group with each UniProt accession a link (clicks stay off the row).
function accessionLinks(group) {
  const parts = accessionsOf(group);
  if (!parts.length) return "—";
  return h("span", {}, parts.flatMap(([tok, acc], i) => [i ? ";" : null,
    acc ? h("a", { href: uniprotUrl(acc), target: "_blank", rel: "noopener", title: `${acc} at UniProt`,
      onclick: (e) => e.stopPropagation() }, tok) : tok]));
}

// Average-linkage clustering of sets by Jaccard distance: a tree of
// {i} leaves and {a, b, h} joins (h: the distance joined at).
function jaccardTree(sets) {
  const n = sets.length;
  const jd = (x, y) => { let k = 0; for (const v of x) if (y.has(v)) k++; const u = x.size + y.size - k; return u ? 1 - k / u : 0; };
  let cl = sets.map((_, i) => ({ node: { i, h: 0 }, size: 1 }));
  let D = sets.map((x) => sets.map((y) => jd(x, y)));
  while (cl.length > 1) {
    let bi = 0, bj = 1;
    for (let i = 0; i < cl.length; i++) for (let j = i + 1; j < cl.length; j++) if (D[i][j] < D[bi][bj]) [bi, bj] = [i, j];
    const a = cl[bi], b = cl[bj], m = { node: { a: a.node, b: b.node, h: D[bi][bj] }, size: a.size + b.size };
    const keep = cl.map((_, k) => k).filter((k) => k !== bi && k !== bj);
    const row = keep.map((k) => (a.size * D[bi][k] + b.size * D[bj][k]) / m.size);
    D = keep.map((k, x) => [...keep.map((k2) => D[k][k2]), row[x]]).concat([[...row, 0]]);
    cl = [...keep.map((k) => cl[k]), m];
  }
  return n ? cl[0].node : null;
}

// A dendrogram of labelled leaves: leaves [{label, title, cls}], tree from jaccardTree.
function dendrogram(leaves, tree, caption) {
  const ns = "http://www.w3.org/2000/svg";
  const el = (tag, attrs, text) => { const e = document.createElementNS(ns, tag); for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v); if (text !== undefined) e.textContent = text; return e; };
  const order = [];
  const walk = (t) => { if ("i" in t) order.push(t.i); else { walk(t.a); walk(t.b); } };
  walk(tree);
  const row = 17, top = 8, tw = 170, x0 = 16, W = 680, H = top * 2 + row * order.length + 18;
  const hmax = Math.max(tree.h || 0, 1e-9);
  const X = (hh) => x0 + tw * (1 - hh / hmax);
  const yOf = new Map(order.map((i, k) => [i, top + row * (k + 0.5)]));
  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, class: "dendro", role: "img", "aria-label": caption });
  const draw = (t) => {
    if ("i" in t) return [X(0), yOf.get(t.i)];
    const [xa, ya] = draw(t.a), [xb, yb] = draw(t.b), x = X(t.h);
    svg.append(el("path", { d: `M${xa},${ya}H${x}V${yb}H${xb}`, class: "branch" }));
    return [x, (ya + yb) / 2];
  };
  if (!("i" in tree)) draw(tree);
  order.forEach((i) => {
    const L = leaves[i], y = yOf.get(i);
    svg.append(el("circle", { cx: X(0), cy: y, r: 3, class: `leaf ${L.cls || ""}` }));
    const t = el("text", { x: X(0) + 8, y: y + 4, class: `lab ${L.cls || ""}` }, L.label.length > 80 ? `${L.label.slice(0, 79)}…` : L.label);
    t.append(el("title", {}, L.title || L.label));
    svg.append(t);
  });
  for (const v of [0, 0.5, 1]) {
    const x = X(v * hmax);
    svg.append(el("text", { x, y: H - 4, "text-anchor": "middle", class: "tick" }, (v * hmax).toFixed(2)));
  }
  return h("figure", { class: "dendro-fig" }, svg, h("figcaption", { class: "small muted" }, caption));
}

// The columns of an enrichment table (clusterProfiler, g:Profiler): id, name,
// p (adjusted), genes; each the column's name or undefined.
const TERM_COLS = { id: ["ID", "native", "term_id"], name: ["Description", "name", "term_name"],
  p: ["p.adjust", "p_value", "pvalue"], genes: ["geneID", "core_enrichment", "intersections", "intersection"] };
const termCols = (row) => Object.fromEntries(Object.keys(TERM_COLS).map((k) => [k, TERM_COLS[k].find((c) => c in row)]));
const termSide = (file, r) => (/_down\.tsv$/.test(file) ? "down" : /_up\.tsv$/.test(file) ? "up" : r.NES < 0 ? "down" : r.NES > 0 ? "up" : "");
const isGoId = (x) => /^GO:\d{7}$/.test(String(x || ""));
const quickGo = (id) => `https://www.ebi.ac.uk/QuickGO/term/${encodeURIComponent(id)}`;

// How GO terms nest, drawn as a tree: tree from /api/go/tree; info: id ->
// {p, side, n (proteins), table} for the shown terms. Children are ordered by
// the best adjusted p in their branch. onPick(id): a shown term clicked.
function goTreeSvg(tree, info, onPick) {
  const ns = "http://www.w3.org/2000/svg";
  const el = (tag, attrs, text) => { const e = document.createElementNS(ns, tag); for (const [k, v] of Object.entries(attrs)) if (v != null) e.setAttribute(k, v); if (text !== undefined) e.textContent = text; return e; };
  const inf = (n) => info.get(n.given) || info.get(n.id) || {};
  const best = new Map();
  const bestP = (n) => {
    if (best.has(n)) return best.get(n);
    let p = n.shown && !n.ref && inf(n).p != null ? +inf(n).p : Infinity;
    for (const c of n.children) p = Math.min(p, bestP(c));
    best.set(n, p);
    return p;
  };
  const rows = [];
  const walk = (n, level, parentRow) => {
    const r = { n, level, parent: parentRow };
    rows.push(r);
    [...n.children].sort((a, b) => a.ref - b.ref || bestP(a) - bestP(b) || a.name.localeCompare(b.name)).forEach((c) => walk(c, level + 1, r));
  };
  tree.roots.forEach((r) => walk(r, 0, null));
  const row = 18, top = 6, ind = 16, x0 = 8, W = 760, pw = 64, H = top * 2 + row * rows.length;
  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, class: "dendro gotree", role: "img", "aria-label": "GO terms nested by the GO hierarchy" });
  rows.forEach((r, k) => { r.x = x0 + ind * r.level; r.y = top + row * (k + 0.5); });
  for (const r of rows) if (r.parent) {
    svg.append(el("path", { d: `M${r.parent.x},${r.parent.y + 4}V${r.y}H${r.x - 4}`, class: `branch${r.n.ref ? " ref" : ""}` }));
  }
  for (const r of rows) {
    const n = r.n, i = inf(n), root = r.level === 0;
    const cls = [n.shown ? "shown" : "ctx", n.ref ? "ref" : "", n.shown ? i.side || "" : "", root ? "root" : ""].filter(Boolean).join(" ");
    const g = el("g", { class: `gonode ${cls}` });
    if (!root) g.append(el("circle", { cx: r.x, cy: r.y, r: n.shown ? 3.5 : 2.5, class: `leaf ${cls}` }));
    const room = Math.max(8, Math.floor((W - pw - r.x - 14) / 6.2));
    let label = root ? n.ns : `${n.ref ? "↳ " : ""}${n.name}${!n.shown && !n.ref ? ` (${n.n})` : ""}`;
    if (label.length > room) label = `${label.slice(0, room - 1)}…`;
    g.append(el("text", { x: r.x + 8, y: r.y + 4, class: `lab ${cls}` }, label));
    if (n.shown && !n.ref && i.p != null) g.append(el("text", { x: W - 4, y: r.y + 4, "text-anchor": "end", class: "pv" }, fmtP(i.p)));
    const tip = root ? `${n.ns} (${n.n} terms)`
      : [`${n.id} ${n.name}${n.given && n.given !== n.id ? ` (${n.given} in the results, now this term)` : ""}`,
        n.shown ? [i.p != null ? `adj. p ${fmtP(i.p)}` : "", i.n != null ? `${i.n} proteins` : "", i.table || ""].filter(Boolean).join(" · ")
          : `Not in the results: joins ${n.n} of the terms shown`,
        n.ref ? "Also drawn above, with its branch" : "",
        n.via.length ? `Between it and the term above: ${n.via.slice(0, 6).join(" › ")}${n.via.length > 6 ? ` and ${n.via.length - 6} more` : ""}` : "",
        n.also.length ? `Also part of / a kind of: ${n.also.join("; ")}` : ""].filter(Boolean).join("\n");
    g.append(el("title", {}, tip));
    if (onPick && n.shown && !root) { g.classList.add("clickable"); g.addEventListener("click", () => onPick(n.given || n.id)); }
    svg.append(g);
  }
  return svg;
}

// A GO nesting tree for terms [{id, name, p, side, n, table}] (non-GO terms
// are counted, not drawn). opts: {onPick(id), max: how many terms (best p first)}.
function goTreePanel(terms, opts = {}) {
  const out = h("div", { class: "small" });
  const ctx = h("input", { type: "checkbox", checked: true });
  const go = terms.filter((t) => isGoId(t.id));
  const best = new Map();
  for (const t of go) { const b = best.get(t.id); if (!b || (t.p ?? 1) < (b.p ?? 1)) best.set(t.id, t); }
  const pick = [...best.values()].sort((a, b) => (a.p ?? 1) - (b.p ?? 1)).slice(0, opts.max || 60);
  const info = new Map(pick.map((t) => [t.id, t]));
  const body = h("div", {});
  const draw = async () => {
    put(body, h("div", { class: "muted" }, h("span", { class: "spinner" }), " Reading the GO hierarchy… (the first time, this downloads go-basic.obo, about 30 MB)"));
    try {
      const r = await api("POST", "/api/go/tree", { ids: pick.map((t) => t.id), context: ctx.checked });
      const missing = r.unknown.length;
      put(body,
        r.roots.length ? h("figure", { class: "dendro-fig" }, goTreeSvg(r, info, opts.onPick),
          h("figcaption", { class: "small muted" },
            `${pick.length}${best.size > pick.length ? ` most significant of ${best.size}` : ""} GO terms, each under the nearest one of them it is a kind or part of (GO ${r.release || "current"}, is_a and part_of). `,
            "Hollow, grey: GO terms not in the results that join two or more branches (count: terms below). ",
            "↳: a term with a second parent here, drawn in full under the first. Blue: up, orange: down. Hover for the terms skipped in between.",
            missing ? ` Not in this GO release (obsolete with no replacement), left out: ${r.unknown.join(", ")}.` : "",
            terms.length > go.length ? ` ${terms.length - go.length} non-GO results (KEGG, Reactome, …) are not in the tree.` : ""))
          : h("div", { class: "muted" }, "None of these terms is in GO."));
    } catch (e) { put(body, h("div", { class: "callout bad" }, e.message)); }
  };
  if (!pick.length) { put(out, h("div", { class: "muted" }, "No GO terms here (KEGG, Reactome and other sources have no GO hierarchy).")); return out; }
  ctx.onchange = draw;
  put(out, h("label", { class: "row tight muted", title: "GO terms that are not in the results but join several branches" }, ctx, "Show joining GO terms"), body);
  draw();
  return out;
}

// Details of the protein group in a table row: UniProt (name, function,
// location, GO terms), the enriched terms of this analysis that contain it
// (as a dendrogram of their gene overlap), and its values across samples.
// ctx: {terms(): Promise of enriched terms [{id, name, p, genes (a Set of
// lower-case symbols or accessions), table, side, node, step}],
// values(group): Promise of a plot element, or null when not quantified}.
// A node's organism parameter set to org (the run's FASTA organism) when its
// step has one that offers it.
function setOrganismOf(n, org) {
  const f = ((CAT[n.step] || {}).fields || []).find((x) => x.key === "go_organism");
  if (org && f && (!f.choices || f.choices.includes(org))) n.params.go_organism = org;
}

// -- networks ------------------------------------------------------------------

// A diverging colour for a log2 fold change (blue down, red up), vmax at full colour.
function fcColor(v, vmax) {
  if (v === null || v === undefined || !isFinite(v)) return "#9aa3ad";
  const t = Math.max(-1, Math.min(1, v / (vmax || 1)));
  const mix = (a, b, f) => a.map((x, i) => Math.round(x + (b[i] - x) * f));
  const c = t < 0 ? mix([247, 247, 247], [33, 102, 172], -t) : mix([247, 247, 247], [178, 24, 43], t);
  return `rgb(${c.join(",")})`;
}

// Positions for a graph: force-directed (Fruchterman-Reingold with a pull to
// the centre), deterministic. nodes [{id}], edges [{a, b, w}] -> Map id -> [x, y].
function forceLayout(nodes, edges, iters = 300) {
  const n = nodes.length, idx = new Map(nodes.map((x, i) => [x.id, i]));
  let seed = 7;
  const rnd = () => ((seed = (seed * 16807) % 2147483647) / 2147483647) * 2 - 1;
  const X = new Float64Array(n), Y = new Float64Array(n);
  for (let i = 0; i < n; i++) { X[i] = rnd(); Y[i] = rnd(); }
  const E = edges.map((e) => [idx.get(e.a), idx.get(e.b), e.w ?? 1]).filter((e) => e[0] !== undefined && e[1] !== undefined);
  const k = Math.sqrt(4 / Math.max(n, 1));
  let t = 0.2;
  const dx = new Float64Array(n), dy = new Float64Array(n);
  for (let it = 0; it < iters && n > 1; it++) {
    dx.fill(0); dy.fill(0);
    for (let i = 0; i < n; i++) for (let j = i + 1; j < n; j++) {
      const ux = X[i] - X[j], uy = Y[i] - Y[j], d2 = ux * ux + uy * uy + 1e-9, f = (k * k) / d2;
      dx[i] += ux * f; dy[i] += uy * f; dx[j] -= ux * f; dy[j] -= uy * f;
    }
    for (const [a, b, w] of E) {
      const ux = X[a] - X[b], uy = Y[a] - Y[b], d = Math.sqrt(ux * ux + uy * uy) + 1e-9, f = (d / k) * w;
      dx[a] -= ux * f; dy[a] -= uy * f; dx[b] += ux * f; dy[b] += uy * f;
    }
    const g = 0.05 * k * Math.sqrt(n);
    for (let i = 0; i < n; i++) {
      dx[i] -= X[i] * g; dy[i] -= Y[i] * g;
      const l = Math.sqrt(dx[i] * dx[i] + dy[i] * dy[i]) + 1e-9, m = Math.min(l, t) / l;
      X[i] += dx[i] * m; Y[i] += dy[i] * m;
    }
    t = Math.max(t * 0.985, 0.002);
  }
  return new Map(nodes.map((x, i) => [x.id, [X[i], Y[i]]]));
}

// An interactive network: nodes [{id, label, r, fill, shape ("circle" |
// "square"), title, cls, showLabel, onClick}], edges [{a, b, w, title}].
// Hover dims all but a node's neighbours; nodes can be dragged.
function networkSvg(nodes, edges, caption) {
  const ns = "http://www.w3.org/2000/svg";
  const el = (tag, attrs, text) => { const e = document.createElementNS(ns, tag); for (const [k, v] of Object.entries(attrs)) if (v != null) e.setAttribute(k, v); if (text !== undefined) e.textContent = text; return e; };
  const pos = forceLayout(nodes, edges);
  const W = 760, H = Math.max(420, Math.min(760, 260 + 4 * nodes.length)), pad = 40;
  const xs = [...pos.values()].map((p) => p[0]), ys = [...pos.values()].map((p) => p[1]);
  const [x0, x1, y0, y1] = [Math.min(...xs), Math.max(...xs), Math.min(...ys), Math.max(...ys)];
  const sx = (W - 2 * pad) / Math.max(x1 - x0, 1e-6), sy = (H - 2 * pad) / Math.max(y1 - y0, 1e-6);
  const P = new Map([...pos].map(([id, [x, y]]) => [id, [pad + (x - x0) * sx, pad + (y - y0) * sy]]));
  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, class: "netview", role: "img", "aria-label": caption || "Network" });
  const gE = el("g", { class: "edges" }), gN = el("g", { class: "nodes" });
  svg.append(gE, gN);
  const nbr = new Map(nodes.map((x) => [x.id, new Set([x.id])]));
  const lines = [];
  for (const e of edges) {
    if (!P.has(e.a) || !P.has(e.b)) continue;
    nbr.get(e.a).add(e.b); nbr.get(e.b).add(e.a);
    const ln = el("line", { class: "edge", "stroke-width": (0.6 + 2.2 * Math.max(0, Math.min(1, ((e.w ?? 0.7) - 0.4) / 0.6))).toFixed(2) });
    if (e.title) ln.append(el("title", {}, e.title));
    gE.append(ln);
    lines.push([ln, e.a, e.b]);
  }
  const groups = new Map();
  const place = () => {
    for (const [ln, a, b] of lines) {
      const [ax, ay] = P.get(a), [bx, by] = P.get(b);
      ln.setAttribute("x1", ax); ln.setAttribute("y1", ay); ln.setAttribute("x2", bx); ln.setAttribute("y2", by);
    }
    for (const [id, g] of groups) { const [x, y] = P.get(id); g.setAttribute("transform", `translate(${x},${y})`); }
  };
  const focus = (id) => {
    const keep = id ? nbr.get(id) : null;
    for (const [nid, g] of groups) g.classList.toggle("dim", !!keep && !keep.has(nid));
    for (const [ln, a, b] of lines) ln.classList.toggle("dim", !!id && a !== id && b !== id);
  };
  let drag = null, moved = false;
  const pt = (ev) => { const r = svg.getBoundingClientRect(); return [(ev.clientX - r.left) * W / r.width, (ev.clientY - r.top) * H / r.height]; };
  for (const x of nodes) {
    const g = el("g", { class: `node ${x.cls || ""}${x.onClick ? " clickable" : ""}` });
    const r = x.r || 5;
    g.append(x.shape === "square"
      ? el("rect", { x: -r, y: -r, width: 2 * r, height: 2 * r, rx: 2, fill: x.fill || "#9aa3ad" })
      : el("circle", { r, fill: x.fill || "#9aa3ad" }));
    if (x.showLabel !== false) g.append(el("text", { x: 0, y: -r - 3, "text-anchor": "middle", class: "nlab" }, x.label.length > 40 ? `${x.label.slice(0, 39)}…` : x.label));
    g.append(el("title", {}, x.title || x.label));
    g.addEventListener("mouseenter", () => { if (!drag) focus(x.id); });
    g.addEventListener("mouseleave", () => { if (!drag) focus(null); });
    g.addEventListener("pointerdown", (ev) => { drag = x.id; moved = false; g.setPointerCapture(ev.pointerId); ev.preventDefault(); });
    g.addEventListener("pointermove", (ev) => { if (drag !== x.id) return; moved = true; P.set(x.id, pt(ev)); place(); });
    g.addEventListener("pointerup", () => { const was = drag; drag = null; if (was === x.id && !moved && x.onClick) x.onClick(); });
    gN.append(g);
    groups.set(x.id, g);
  }
  place();
  return svg;
}

// A colour key for log2 fold changes.
function fcLegend(vmax, extra) {
  const stops = [-1, -0.5, 0, 0.5, 1].map((t) => fcColor(t * vmax, vmax)).join(",");
  return h("div", { class: "row small muted net-legend" },
    h("span", {}, `log2 FC −${+vmax.toPrecision(2)}`),
    h("span", { class: "fc-bar", style: `background:linear-gradient(90deg,${stops})` }),
    h("span", {}, `+${+vmax.toPrecision(2)}`), extra || null);
}
const fcScale = (vals) => {
  const a = vals.filter((v) => v !== null && isFinite(v)).map(Math.abs).sort((x, y) => x - y);
  return Math.max(0.5, a.length ? a[Math.floor(0.98 * (a.length - 1))] : 1);
};

// Terms of an enrichment table with their proteins (a cnetplot): squares the
// top terms (size: -log10 adj. p), circles their proteins coloured by log2 FC
// (from the step's genemap_<key>.tsv when there is one, else by list).
async function termNetwork(holder, terms, path, v, opts) {
  put(holder, h("div", { class: "muted small" }, h("span", { class: "spinner" }), " Drawing…"));
  const top = [...terms].filter((t) => t.genes.length).sort((a, b) => (a.p ?? 1) - (b.p ?? 1)).slice(0, opts.max);
  if (!top.length) { put(holder, h("div", { class: "muted small" }, "No terms with proteins.")); return; }
  const m = /(^|\/)(?:rna_)?(?:enrich_(.+)_(?:up|down)|gsea_(.+))\.tsv$/.exec(path);
  const key = m ? m[2] || m[3] : null;
  let gm = new Map();
  if (key && !/(^|\/)rna_/.test(path)) {
    const rows = await fetchTable(path.replace(/[^/]+$/, `genemap_${key}.tsv`), v).catch(() => []);
    gm = new Map(rows.map((r) => [String(r.symbol ?? "").toLowerCase(), r]));
  }
  const fcs = [...gm.values()].map((r) => r.log2FC);
  const vmax = fcScale(fcs);
  const nodes = [], edges = [], seen = new Map();
  const pmax = Math.max(...top.map((t) => -Math.log10(Math.max(t.p ?? 1, 1e-300))), 1);
  top.forEach((t, i) => {
    const tid = `t${i}`;
    nodes.push({ id: tid, label: t.name || t.id, shape: "square", cls: "term",
      r: 5 + 6 * (-Math.log10(Math.max(t.p ?? 1, 1e-300)) / pmax), fill: t.side === "down" ? "#d97a1f" : t.side === "up" ? "#2f6fd0" : "#6b7480",
      title: `${t.id} ${t.name}\nadj. p ${fmtP(t.p)} · ${t.genes.length} proteins`, onClick: () => opts.onTerm(t.id) });
    for (const g of t.genes) {
      const k = g.toLowerCase();
      if (!seen.has(k)) {
        const r = gm.get(k);
        const pid = `g${seen.size}`;
        seen.set(k, { pid, n: 0 });
        nodes.push({ id: pid, label: g, cls: "prot", r: 4,
          fill: r ? fcColor(r.log2FC, vmax) : t.side === "down" ? "#d97a1f" : "#2f6fd0",
          title: r ? `${g} (${r["Protein.Group"]})\nlog2 FC ${fmtCell(r.log2FC)} · p ${fmtP(r["P.value"])}` : g,
          onClick: r && opts.onProtein ? () => opts.onProtein({ "Protein.Group": r["Protein.Group"], Genes: g, log2FC: r.log2FC, "P.value": r["P.value"] }, "Protein.Group") : null });
      }
      seen.get(k).n++;
      edges.push({ a: tid, b: seen.get(k).pid, w: 0.6 });
    }
  });
  const many = seen.size > 120;
  for (const x of nodes) if (x.cls === "prot") x.showLabel = !many || seen.get(x.label.toLowerCase()).n > 1;
  put(holder,
    networkSvg(nodes, edges, "Terms and their proteins"),
    fcLegend(vmax, h("span", {}, gm.size ? "" : " (no fold changes for this table: proteins coloured by list)")),
    h("div", { class: "small muted" }, `${top.length} terms (squares; size: −log10 adj. p; blue up, orange down) and their ${seen.size} proteins (circles${gm.size ? ", coloured by log2 FC" : ""}). `,
      many ? "Only proteins in two or more of the terms are labelled. " : "", "Hover to show a node's links; drag to move; click a term for its row", gm.size && opts.onProtein ? ", a protein for its details." : "."));
}

// A STRING step's network for one comparison (base: the tables' path
// without _nodes.tsv / _edges.tsv), coloured by log2 FC.
async function stringNetwork(holder, base, v, opts) {
  put(holder, h("div", { class: "muted small" }, h("span", { class: "spinner" }), " Drawing…"));
  try {
    const [nrows, erows] = await Promise.all([fetchTable(`${base}_nodes.tsv`, v), fetchTable(`${base}_edges.tsv`, v).catch(() => [])]);
    const lone = h("input", { type: "checkbox" });
    const box = h("div", {});
    const draw = () => {
      const vmax = fcScale(nrows.map((r) => r.log2FC));
      const shown = nrows.filter((r) => lone.checked || r.degree > 0);
      const ids = new Set(shown.map((r) => String(r["Protein.Group"])));
      const many = shown.length > 120;
      const byDeg = [...shown].sort((a, b) => b.degree - a.degree);
      const labelled = new Set(byDeg.slice(0, many ? 80 : shown.length).map((r) => String(r["Protein.Group"])));
      const nodes = shown.map((r) => {
        const g = String(r["Protein.Group"]);
        return { id: g, label: String(r.name || g), r: 3.5 + 1.6 * Math.sqrt(r.degree || 0), fill: fcColor(r.log2FC, vmax), cls: r.string_id ? "prot" : "prot unknown",
          showLabel: labelled.has(g),
          title: `${r.name} (${g})\nlog2 FC ${fmtCell(r.log2FC)} · p ${fmtP(r["P.value"])} · ${r.degree} interactions${r.string_id ? "" : "\nnot in STRING"}`,
          onClick: opts.onProtein ? () => opts.onProtein({ "Protein.Group": g, Genes: r.name, log2FC: r.log2FC, "P.value": r["P.value"] }, "Protein.Group") : null };
      });
      const edges = erows.filter((e) => ids.has(String(e.group_a)) && ids.has(String(e.group_b)))
        .map((e) => ({ a: String(e.group_a), b: String(e.group_b), w: e.score, title: `${e.name_a} – ${e.name_b}: score ${e.score}` }));
      put(box, shown.length ? networkSvg(nodes, edges, "STRING network") : h("div", { class: "muted small" }, "No interactions among these proteins at this score."),
        fcLegend(vmax),
        h("div", { class: "small muted" }, `${shown.length} proteins, ${edges.length} interactions (line width: STRING score). `,
          many ? "The 80 with most interactions are labelled. " : "", "Hover to show a protein's partners; drag to move", opts.onProtein ? "; click for its details." : "."));
    };
    lone.onchange = draw;
    const nLone = nrows.filter((r) => !(r.degree > 0)).length;
    put(holder, nLone ? h("label", { class: "row tight small muted" }, lone, `Show the ${nLone} protein${nLone === 1 ? "" : "s"} without interactions`) : null, box);
    draw();
  } catch (e) { put(holder, h("div", { class: "callout bad" }, e.message)); }
}

// The protein's compartments and complexes, from the Localization & complexes
// steps of the analysis (a: from the analysis view's annotations()).
function drawAnnot(box, group, a) {
  if (!a.compartments.length && !a.complexes.length) { put(box, "No Localization & complexes step has run in this analysis."); return; }
  box.className = "small";
  const comp = [...new Set(a.compartments.filter((r) => String(r["Protein.Group"]) === group)
    .flatMap((r) => String(r.compartments || "").split(";")).map((x) => x.trim()).filter(Boolean))];
  const byCpx = new Map();
  for (const c of a.complexes) {
    const mine = c.members.filter((m) => String(m["Protein.Group"]) === group);
    for (const m of mine) {
      if (!byCpx.has(m.complex)) byCpx.set(m.complex, { id: m.complex, name: m.name, rows: [] });
      byCpx.get(m.complex).rows.push({ key: c.key, members: c.members.filter((x) => x.complex === m.complex),
        stats: c.table.find((x) => x.complex === m.complex) || {} });
    }
  }
  const strip = (members) => {
    const ns = "http://www.w3.org/2000/svg";
    const ms = [...members].sort((x, y) => (y.measured === true) - (x.measured === true) || (y.log2FC ?? -99) - (x.log2FC ?? -99));
    const vmax = fcScale(ms.map((x) => x.log2FC));
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("width", 12 * ms.length + 4); svg.setAttribute("height", 14); svg.setAttribute("class", "cpx-strip");
    ms.forEach((x, i) => {
      const c = document.createElementNS(ns, "circle");
      const me = String(x["Protein.Group"]) === group;
      c.setAttribute("cx", 8 + 12 * i); c.setAttribute("cy", 7); c.setAttribute("r", me ? 5 : 4);
      c.setAttribute("fill", x.measured === true ? fcColor(x.log2FC, vmax) : "none");
      c.setAttribute("stroke", me ? "#000" : x.measured === true ? "rgba(0,0,0,.35)" : "#9aa3ad");
      c.setAttribute("stroke-width", me ? 1.6 : 0.8);
      const t = document.createElementNS(ns, "title");
      t.textContent = `${x.gene}${x.measured === true ? `: log2 FC ${fmtCell(x.log2FC)}${x.list ? ` (${x.list})` : ""}` : ": not measured"}`;
      c.append(t); svg.append(c);
    });
    return svg;
  };
  put(box,
    h("div", {}, h("span", { class: "muted" }, "Compartments (GO): "), comp.length ? comp.join(", ") : "none of the main compartments"),
    byCpx.size ? h("div", { class: "cpx-list" }, [...byCpx.values()].map((c) => h("div", { class: "cpx" },
      h("div", {}, h("a", { href: `https://www.ebi.ac.uk/complexportal/complex/${encodeURIComponent(c.id)}`, target: "_blank", rel: "noopener" }, c.name),
        h("span", { class: "muted" }, ` ${c.id}`)),
      c.rows.map((r) => h("div", { class: "row tight", style: "gap:8px" },
        h("span", { class: "muted", style: "min-width:120px" }, r.key), strip(r.members),
        h("span", { class: "muted" }, `${r.stats.measured ?? "?"}/${r.stats.subunits ?? "?"} measured · ↑${r.stats.up ?? 0} ↓${r.stats.down ?? 0}`,
          r.stats.best_adj_p != null ? ` · adj. p ${fmtP(r.stats.best_adj_p)}` : "")))))) :
      h("div", { class: "muted" }, "In no Complex Portal complex with enough measured subunits."),
    byCpx.size ? h("div", { class: "muted" }, "Dots: the complex's subunits by log2 FC (red up, blue down; hollow: not measured); ringed: this protein.") : null);
}

let protTermView = "shared";  // the protein panel's term view, kept between panels
function showProtein(row, col, ctx) {
  const group = String(row[col]);
  const accs = accessionsOf(group).map(([, a]) => a).filter(Boolean);
  const genes = String(row.Genes ?? row.Gene ?? row.gene ?? "").split(";").map((x) => x.trim()).filter(Boolean);
  const head = h("div", { class: "row wrap small", style: "gap:6px 14px" },
    h("span", {}, "Protein group ", h("b", {}, accessionLinks(group))),
    genes.length ? h("span", {}, "Gene ", h("b", {}, genes.join("; "))) : null);
  const uni = h("div", { class: "muted small" }, accs.length ? [h("span", { class: "spinner" }), " Reading UniProt…"] : "No UniProt accession in this protein group.");
  const terms = h("div", { class: "muted small" }, h("span", { class: "spinner" }), " Looking for enriched terms…");
  const annot = h("div", { class: "muted small" }, h("span", { class: "spinner" }), " Looking for compartments and complexes…");
  const values = h("div", {});
  const fields = Object.entries(row).filter(([k, v]) => k !== col && !k.startsWith("__") && v !== null && v !== "");
  const sect = (title, ...kids) => h("section", { class: "prot-sect" }, h("h3", {}, title), ...kids);
  const m = modal(genes[0] || accs[0] || group, h("div", { class: "prot-panel" },
    head,
    accs.length > 1 ? h("div", { class: "muted small" }, `${accs.length} accessions in the group; UniProt details are for the first, ${accs[0]}.`) : null,
    sect("UniProt", uni),
    fields.length ? sect("In this table", h("dl", { class: "kv small" }, fields.flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, String(fmtCell(v)))]))) : null,
    sect("Enriched terms with this protein", terms),
    ctx.annotations ? sect("Localization & complexes", annot) : null,
    sect("Across samples", values,
      h("button", { class: "small", onclick: async (e) => {
        e.target.disabled = true;
        put(values, h("span", { class: "spinner" }), " Reading…");
        try {
          put(values, (await ctx.values(group)) || h("div", { class: "muted small" }, "Not quantified at this step."));
        } catch (err) { put(values, h("div", { class: "muted small" }, err.message)); }
        e.target.remove();
      } }, "Show values across samples"))),
    [accs.length ? h("a", { class: "btn", href: uniprotUrl(accs[0]), target: "_blank", rel: "noopener" }, "Open in UniProt") : null,
      h("button", { onclick: () => m.close() }, "Close")]);
  $("#modal-root").lastChild.querySelector(".modal").style.width = "min(820px, 100%)";

  let entry = null, found = null;
  const keys = () => new Set([...genes, ...accs, ...accs.map((a) => a.replace(/-\d+$/, "")), ...(entry && !entry.error ? [entry.gene, ...(entry.synonyms || [])] : [])]
    .filter(Boolean).map((x) => x.toLowerCase()));
  const drawUni = () => {
    if (!entry) return;
    if (entry.error) { put(uni, `UniProt: ${entry.error}.`); return; }
    const enrichedIds = new Set((found || []).map((t) => t.id));
    const byAspect = {};
    for (const g of entry.go || []) (byAspect[g.aspect] = byAspect[g.aspect] || []).push(g);
    const goLink = (g) => h("a", { href: `https://www.ebi.ac.uk/QuickGO/term/${encodeURIComponent(g.id)}`, target: "_blank", rel: "noopener", title: `${g.id}${g.evidence ? ` (evidence ${g.evidence})` : ""}` }, g.term);
    uni.className = "small";
    put(uni,
      h("div", {}, h("b", {}, entry.name || "(no name)"), " · ", h("i", {}, entry.organism),
        entry.length ? ` · ${entry.length} aa` : "", " · ",
        h("a", { href: entry.url, target: "_blank", rel: "noopener" }, entry.entry || entry.accession),
        entry.reviewed ? h("span", { class: "badge done", title: "Swiss-Prot (reviewed)" }, "reviewed") : h("span", { class: "badge", title: "TrEMBL (unreviewed)" }, "unreviewed")),
      entry.gene ? h("div", { class: "muted" }, `Gene ${entry.gene}${entry.synonyms && entry.synonyms.length ? ` (also ${entry.synonyms.join(", ")})` : ""}`) : null,
      entry.function.length ? h("p", { class: "prot-func" }, entry.function.join(" ")) : null,
      entry.location.length ? h("div", {}, h("span", { class: "muted" }, "Location: "), entry.location.join(", ")) : null,
      entry.keywords.length ? h("div", {}, h("span", { class: "muted" }, "Keywords: "), entry.keywords.join(", ")) : null,
      entry.go.length ? h("details", { open: entry.go.length <= 30 || null },
        h("summary", {}, `GO terms (${entry.go.length})`, enrichedIds.size ? h("span", { class: "muted" }, " · ★ enriched in this analysis") : null),
        entry.go.length >= 2 ? h("button", { class: "small link", style: "margin:2px 0 4px", onclick: (e) => {
          e.target.replaceWith(goTreePanel(entry.go.map((g) => ({ id: g.id, name: g.term, side: enrichedIds.has(g.id) ? "enriched" : "",
            table: enrichedIds.has(g.id) ? "★ enriched in this analysis" : g.evidence ? `evidence ${g.evidence}` : "" })), { max: 300 }));
        } }, "Show how they nest") : null,
        ["biological process", "molecular function", "cellular component"].filter((a) => byAspect[a]).map((a) =>
          h("div", { class: "go-aspect" }, h("div", { class: "muted" }, a),
            h("ul", {}, byAspect[a].sort((x, y) => enrichedIds.has(y.id) - enrichedIds.has(x.id) || x.term.localeCompare(y.term))
              .map((g) => h("li", {}, enrichedIds.has(g.id) ? h("span", { class: "star", title: "Enriched in this analysis" }, "★ ") : null, goLink(g))))))) : null);
  };
  const drawTerms = (all) => {
    const k = keys();
    found = all.filter((t) => [...k].some((x) => t.genes.has(x)));
    drawUni();
    if (!all.length) { put(terms, "No enrichment results in this analysis yet."); return; }
    if (!found.length) { put(terms, "In none of the enriched terms of this analysis."); return; }
    // One leaf per term (its best result), for the dendrogram.
    const best = new Map();
    for (const t of found) { const id = t.id || t.name; const b = best.get(id); if (!b || (t.p ?? 1) < (b.p ?? 1)) best.set(id, t); }
    const uniq = [...best.values()].sort((a, b) => (a.p ?? 1) - (b.p ?? 1)).slice(0, 40);
    terms.className = "small";
    const shared = () => (uniq.length >= 3 ? dendrogram(uniq.map((t) => ({ label: t.name || t.id, cls: t.side, title: `${t.id} ${t.name}\n${t.table}${t.p != null ? `\nadj. p ${fmtP(t.p)}` : ""}\n${t.genes.size} proteins` })),
      jaccardTree(uniq.map((t) => t.genes)),
      `The ${uniq.length}${best.size > uniq.length ? ` most significant of ${best.size}` : ""} terms, clustered by the proteins they share (average linkage, Jaccard distance); blue: up, orange: down.`) : null);
    const nGo = [...best.keys()].filter(isGoId).length;
    const treeBox = h("div", {});
    const modes = { shared: "Shared proteins", go: "GO hierarchy" };
    const bar = h("div", { class: "seg small", role: "group", "aria-label": "Arrange the terms by" });
    const setMode = (m) => {
      protTermView = m;
      bar.querySelectorAll("button").forEach((b) => b.classList.toggle("on", b.dataset.m === m));
      put(treeBox, m === "go" ? goTreePanel([...best.values()].map((t) => ({ ...t, n: t.genes.size })), { max: 40 }) : shared());
    };
    for (const [m, label] of Object.entries(modes)) bar.append(h("button", { type: "button", "data-m": m, onclick: () => setMode(m) }, label));
    setMode(nGo >= 2 && (protTermView === "go" || uniq.length < 3) ? "go" : "shared");
    put(terms,
      nGo >= 2 ? h("div", { class: "row small", style: "margin-bottom:4px" }, h("span", { class: "muted" }, "Arrange by"), bar) : null,
      treeBox,
      dataTable({ maxHeight: 260, rows: found, state: { key: "p", dir: 1 }, cols: [
        { key: "name", label: "Term", fmt: (t) => (/^GO:/.test(t.id) ? h("a", { href: `https://www.ebi.ac.uk/QuickGO/term/${encodeURIComponent(t.id)}`, target: "_blank", rel: "noopener", title: t.id }, t.name || t.id) : t.name || t.id) },
        { key: "side", label: "Side", fmt: (t) => t.side || "—" },
        { key: "p", label: "adj. p", fmt: (t) => fmtP(t.p) },
        { key: "n", label: "Proteins", val: (t) => t.genes.size, fmt: (t) => String(t.genes.size) },
        { key: "table", label: "Result", fmt: (t) => h("span", { title: `${t.step} ${t.node}` }, t.table) }] }));
  };
  if (accs.length) api("GET", `/api/uniprot?${new URLSearchParams({ acc: accs[0] })}`)
    .then((r) => { entry = r; drawUni(); if (found) ctx.terms().then(drawTerms); }, (e) => { entry = { error: e.message }; drawUni(); });
  ctx.terms().then(drawTerms, (e) => put(terms, e.message));
  if (ctx.annotations) ctx.annotations().then((a) => drawAnnot(annot, group, a), (e) => put(annot, e.message));
}

// Plots one after another in a large view (arrow keys move between them).
// ctl (optional): {figure(item, img): the selectable plot for an item with a
// hit map, bar(): the selection bar}.
function lightbox(items, start, ctl) {
  let i = start || 0;
  const holder = h("div", { class: "lightbox-holder" });
  const cap = h("div", { class: "small muted", style: "margin-top:6px" });
  const note = h("div", { class: "info-box small", style: "text-align:left" });
  const show = () => {
    const it = items[i];
    const img = h("img", { class: "lightbox-img", src: it.url, alt: it.title });
    put(holder, it.hits && ctl ? ctl.figure(it, img) : img);
    cap.textContent = `${it.title}${it.caption ? ` — ${it.caption}` : ""}${items.length > 1 ? `  (${i + 1} / ${items.length})` : ""}`;
    note.textContent = it.info || "";
    note.hidden = !it.info;
  };
  const move = (d) => { i = (i + d + items.length) % items.length; show(); };
  const onKey = (e) => { if (e.key === "ArrowRight") move(1); if (e.key === "ArrowLeft") move(-1); };
  document.addEventListener("keydown", onKey);
  const m = modal(items[i].title, h("div", { style: "text-align:center" }, holder, cap, note, ctl && ctl.bar ? ctl.bar() : null), [
    items.length > 1 ? h("button", { onclick: () => move(-1) }, "‹ Previous") : null,
    items.length > 1 ? h("button", { onclick: () => move(1) }, "Next ›") : null,
    h("a", { class: "btn", href: items[i].url, target: "_blank", onclick: (e) => { e.currentTarget.href = items[i].url; } }, "Open"),
    h("button", { onclick: () => { document.removeEventListener("keydown", onKey); m.close(); } }, "Close")]);
  $("#modal-root").lastChild.querySelector(".modal").style.width = "min(1200px, 100%)";
  const bg = $("#modal-root").lastChild;
  new MutationObserver((_, obs) => { if (!bg.isConnected) { document.removeEventListener("keydown", onKey); obs.disconnect(); } })
    .observe($("#modal-root"), { childList: true });
  show();
}

// -- selecting runs and protein groups --------------------------------------------

const KIND_NAMES = { run: ["run", "runs"], protein: ["protein group", "protein groups"] };
const kindName = (k, n) => (KIND_NAMES[k] || [k, `${k}s`])[n === 1 ? 0 : 1];

// The selected runs and protein groups of a workspace, shared by its plots
// and tables. Items: [id, label or null]. from: the node picked from, or
// {node, what} (what: the plot or table); src[kind]: every place picked from.
function makePick() {
  const sel = { run: new Map(), protein: new Map() };
  const src = { run: new Map(), protein: new Map() };
  const subs = new Set();
  const fire = () => [...subs].forEach((f) => f());
  const noteFrom = (k, from) => {
    if (!from) return;
    const f = typeof from === "string" ? { node: from } : from;
    pick.from = f.node;
    src[k].set(`${f.node}|${f.what || ""}`, f);
  };
  const set = (k, items, from, keep) => {
    if (!sel[k]) return;
    if (!keep) { sel[k].clear(); src[k].clear(); }
    for (const [id, label] of items) sel[k].set(String(id), label || null);
    noteFrom(k, from);
    fire();
  };
  const pick = {
    sel, src, from: null,
    has: (k, id) => !!sel[k] && sel[k].has(String(id)),
    count: (k) => (sel[k] ? sel[k].size : 0),
    replace: (k, items, from) => set(k, items, from, false),
    add: (k, items, from) => set(k, items, from, true),
    toggle(k, items, from) {
      if (!sel[k]) return;
      const on = items.every(([id]) => sel[k].has(String(id)));
      if (on) items.forEach(([id]) => sel[k].delete(String(id)));
      else items.forEach(([id, label]) => sel[k].set(String(id), label || null));
      if (!sel[k].size) src[k].clear(); else noteFrom(k, from);
      fire();
    },
    clear(k) { (k ? [k] : Object.keys(sel)).forEach((x) => { if (sel[x]) { sel[x].clear(); src[x].clear(); } }); fire(); },
    refresh: fire,
    on(fn) { subs.add(fn); return () => subs.delete(fn); },
  };
  return pick;
}

// A plot's hit map: proteomeio's <plot>.hits.json, where each selectable run
// or protein group is drawn, in pixels of the PNG (see proteomeio/hits.py).
const hitCache = new Map();
function fetchHits(url) {
  if (!hitCache.has(url)) {
    if (hitCache.size > 60) hitCache.delete(hitCache.keys().next().value);
    hitCache.set(url, fetch(url).then((r) => (r.ok ? r.json() : null)).catch(() => null));
  }
  return hitCache.get(url);
}

const SVG_NS = "http://www.w3.org/2000/svg";
const svgEl = (tag, attrs) => { const e = document.createElementNS(SVG_NS, tag); for (const [k, v] of Object.entries(attrs || {})) e.setAttribute(k, v); return e; };

// img with a transparent layer over it: hover names the run / protein group
// under the pointer; click selects it (Shift, Ctrl or Cmd: add / remove);
// dragging a rectangle selects everything inside (heatmaps: the rows, or the
// columns when started on the column labels; Alt: columns); clicking a
// tagged axis opens its table (PCA loadings). Double-click: ctl.onEnlarge.
// ctl: {pick, from, onAxis(axis), onEnlarge}.
function hitFigure(img, url, ctl) {
  const pick = ctl.pick;
  const svg = svgEl("svg", { class: "hitlayer", "aria-hidden": "true" });
  const tip = h("div", { class: "hit-tip", hidden: true });
  const wrap = h("div", { class: "hitwrap", tabindex: "0", "data-hits": url }, img, svg, tip);
  const gSel = svgEl("g"), gHover = svgEl("g"), drag = svgEl("rect", { class: "hit-drag", visibility: "hidden" });
  svg.append(gSel, gHover, drag);
  let H = null, down = null, hover = null;
  fetchHits(url).then((x) => {
    if (!x || !x.width) return;
    H = x;
    svg.setAttribute("viewBox", `0 0 ${x.width} ${x.height}`);
    svg.setAttribute("preserveAspectRatio", "none");
    wrap.classList.add("live");
    const kinds = new Set(x.layers.flatMap((L) => (L.type === "grid" ? [L.rows, L.cols] : [L]).filter(Boolean).map((q) => q.kind)));
    wrap.title = `Click or drag to select ${[...kinds].map((k) => kindName(k, 2)).join(" or ")}; Shift-click adds. Double-click to enlarge.`;
    paint();
  });
  const off = pick.on(() => { if (!wrap.isConnected) { if (wrap._seen) off(); return; } wrap._seen = true; paint(); });

  const scale = () => { const r = svg.getBoundingClientRect(); return r.width ? H.width / r.width : 1; };
  const toHit = (e) => { const r = svg.getBoundingClientRect(); return [(e.clientX - r.left) * H.width / r.width, (e.clientY - r.top) * H.height / r.height]; };
  const lo = (a, b) => Math.min(a, b), hi = (a, b) => Math.max(a, b);
  const idx = (v, a, b, n) => Math.min(n - 1, Math.max(0, Math.floor(((v - a) / (b - a)) * n)));
  const named = (spec, i) => [spec.ids[i], spec.labels ? spec.labels[i] : null];

  // What is at (x, y): {kind, item} | {axis} | {grid, part, ri, ci}.
  function at(x, y) {
    const s = scale(), r = 7 * s;
    let best = null, bd = r * r;
    for (const L of H.layers) {
      if (L.type !== "points") continue;
      for (let i = 0; i < L.xy.length; i++) {
        const dx = L.xy[i][0] - x, dy = L.xy[i][1] - y, d = dx * dx + dy * dy;
        if (d <= bd) { bd = d; best = { kind: L.kind, item: named(L, i), layer: L, i }; }
      }
    }
    if (best) return best;
    for (const a of H.axes || []) if (x >= a.box[0] && x <= a.box[2] && y >= a.box[1] && y <= a.box[3]) return { axis: a };
    for (const g of H.layers) {
      if (g.type !== "grid") continue;
      const [x0, y0, x1, y1] = g.box;
      const inX = x >= lo(x0, x1) && x <= hi(x0, x1), inY = y >= lo(y0, y1) && y <= hi(y0, y1);
      const mx = hi(Math.abs(x1 - x0) * 0.6, 260 * s), my = hi(Math.abs(y1 - y0) * 0.6, 200 * s);
      const ri = g.rows ? idx(y, y0, y1, g.rows.ids.length) : null;
      const ci = g.cols ? idx(x, x0, x1, g.cols.ids.length) : null;
      if (inX && inY) return { grid: g, part: "cell", ri, ci };
      if (inY && g.rows && x < lo(x0, x1) && x > lo(x0, x1) - mx) return { grid: g, part: "row", ri };
      if (inX && g.cols && ((y > hi(y0, y1) && y < hi(y0, y1) + my) || (y < lo(y0, y1) && y > lo(y0, y1) - my))) return { grid: g, part: "col", ci };
    }
    return null;
  }
  // The dimension of a grid a hit selects: "rows" or "cols".
  const dimOf = (t, alt) => (t.part === "row" ? "rows" : t.part === "col" ? "cols"
    : t.grid.rows && t.grid.cols ? (alt ? "cols" : "rows") : t.grid.rows ? "rows" : "cols");

  function paint() {
    if (!H) return;
    const s = scale();
    gSel.replaceChildren();
    for (const L of H.layers) {
      if (L.type === "points") {
        if (!pick.count(L.kind)) continue;
        L.ids.forEach((id, i) => {
          if (pick.has(L.kind, id)) gSel.append(svgEl("circle", { cx: L.xy[i][0], cy: L.xy[i][1], r: 6 * s, class: "hit-sel" }));
        });
        continue;
      }
      const [x0, y0, x1, y1] = L.box;
      for (const [dim, spec] of [["rows", L.rows], ["cols", L.cols]]) {
        if (!spec || !pick.count(spec.kind)) continue;
        const n = spec.ids.length;
        spec.ids.forEach((id, i) => {
          if (!pick.has(spec.kind, id)) return;
          const a = (dim === "rows" ? y0 : x0) + (i / n) * ((dim === "rows" ? y1 - y0 : x1 - x0));
          const b = (dim === "rows" ? y0 : x0) + ((i + 1) / n) * ((dim === "rows" ? y1 - y0 : x1 - x0));
          const w = Math.max(Math.abs(b - a), 2 * s);
          gSel.append(dim === "rows"
            ? svgEl("rect", { x: lo(x0, x1), y: lo(a, b), width: Math.abs(x1 - x0), height: w, class: "hit-band" })
            : svgEl("rect", { x: lo(a, b), y: lo(y0, y1), width: w, height: Math.abs(y1 - y0), class: "hit-band" }));
        });
      }
    }
    paintHover();
  }
  function paintHover() {
    gHover.replaceChildren();
    const t = hover;
    if (!t || !H) return;
    const s = scale();
    if (t.layer) gHover.append(svgEl("circle", { cx: t.layer.xy[t.i][0], cy: t.layer.xy[t.i][1], r: 7 * s, class: "hit-hover" }));
    else if (t.axis) gHover.append(svgEl("rect", { x: t.axis.box[0], y: t.axis.box[1], width: t.axis.box[2] - t.axis.box[0], height: t.axis.box[3] - t.axis.box[1], class: "hit-axis" }));
    else if (t.grid) {
      const [x0, y0, x1, y1] = t.grid.box;
      if (t.ri !== null && t.ri !== undefined && t.part !== "col") {
        const n = t.grid.rows.ids.length, a = y0 + (t.ri / n) * (y1 - y0), b = y0 + ((t.ri + 1) / n) * (y1 - y0);
        gHover.append(svgEl("rect", { x: lo(x0, x1), y: lo(a, b), width: Math.abs(x1 - x0), height: Math.max(Math.abs(b - a), s), class: "hit-hover-band" }));
      }
      if (t.ci !== null && t.ci !== undefined && t.part !== "row") {
        const n = t.grid.cols.ids.length, a = x0 + (t.ci / n) * (x1 - x0), b = x0 + ((t.ci + 1) / n) * (x1 - x0);
        gHover.append(svgEl("rect", { x: lo(a, b), y: lo(y0, y1), width: Math.max(Math.abs(b - a), s), height: Math.abs(y1 - y0), class: "hit-hover-band" }));
      }
    }
  }
  const show = ([id, label]) => (label && label !== id ? `${label} (${id})` : id);
  function tipText(t) {
    if (t.item) return show(t.item);
    if (t.axis) return `${t.axis.title}: click for its table`;
    const parts = [];
    if (t.part !== "col" && t.grid.rows) parts.push(`${t.grid.cols && t.part === "cell" ? "row: " : ""}${show(named(t.grid.rows, t.ri))}`);
    if (t.part !== "row" && t.grid.cols) parts.push(`${t.grid.rows && t.part === "cell" ? "column: " : ""}${show(named(t.grid.cols, t.ci))}`);
    return parts.join(" · ");
  }
  function moveTip(e, text) {
    if (!text) { tip.hidden = true; return; }
    const r = wrap.getBoundingClientRect();
    tip.textContent = text;
    tip.hidden = false;
    const x = e.clientX - r.left, y = e.clientY - r.top;
    tip.style.left = `${Math.min(x + 12, r.width - tip.offsetWidth - 4)}px`;
    tip.style.top = `${y + 16 + tip.offsetHeight > r.height ? y - tip.offsetHeight - 8 : y + 16}px`;
  }

  // Items in the rectangle (x0, y0)-(x1, y1); start: what the drag began on.
  function inRect(x0, y0, x1, y1, start, alt) {
    const out = {};
    const add = (k, item) => { (out[k] = out[k] || []).push(item); };
    for (const L of H.layers) {
      if (L.type === "points") {
        L.xy.forEach(([x, y], i) => { if (x >= x0 && x <= x1 && y >= y0 && y <= y1) add(L.kind, named(L, i)); });
        continue;
      }
      if (!start || start.grid !== L) continue;
      const dim = dimOf(start, alt), spec = L[dim];
      const [gx0, gy0, gx1, gy1] = L.box;
      const n = spec.ids.length;
      const [a, b] = dim === "rows" ? [idx(y0, gy0, gy1, n), idx(y1, gy0, gy1, n)] : [idx(x0, gx0, gx1, n), idx(x1, gx0, gx1, n)];
      for (let i = lo(a, b); i <= hi(a, b); i++) add(spec.kind, named(spec, i));
    }
    return out;
  }

  svg.addEventListener("pointerdown", (e) => {
    if (!H || e.button !== 0) return;
    const [x, y] = toHit(e);
    down = { x, y, e, start: at(x, y), moved: false };
    svg.setPointerCapture(e.pointerId);
    wrap.focus({ preventScroll: true });
  });
  svg.addEventListener("pointermove", (e) => {
    if (!H) return;
    const [x, y] = toHit(e);
    if (down) {
      if (!down.moved && Math.hypot(e.clientX - down.e.clientX, e.clientY - down.e.clientY) < 5) return;
      down.moved = true;
      Object.entries({ x: lo(down.x, x), y: lo(down.y, y), width: Math.abs(x - down.x), height: Math.abs(y - down.y), visibility: "visible" })
        .forEach(([k, v]) => drag.setAttribute(k, v));
      tip.hidden = true;
      return;
    }
    hover = at(x, y);
    svg.style.cursor = hover && hover.axis ? "pointer" : hover ? "crosshair" : "default";
    paintHover();
    moveTip(e, hover && tipText(hover));
  });
  svg.addEventListener("pointerleave", () => { if (!down) { hover = null; paintHover(); tip.hidden = true; } });
  svg.addEventListener("pointerup", (e) => {
    if (!down) return;
    const d = down;
    down = null;
    drag.setAttribute("visibility", "hidden");
    const more = e.shiftKey || e.metaKey || e.ctrlKey;
    if (d.moved) {
      const [x, y] = toHit(e);
      const got = inRect(lo(d.x, x), lo(d.y, y), hi(d.x, x), hi(d.y, y), d.start && d.start.grid ? d.start : null, e.altKey);
      if (!Object.keys(got).length && !more) { pick.clear(); return; }
      for (const [k, items] of Object.entries(got)) (more ? pick.add : pick.replace)(k, items, ctl.from);
      return;
    }
    const t = d.start;
    if (!t) { if (!more) pick.clear(); return; }
    if (t.axis) { if (ctl.onAxis) ctl.onAxis(t.axis); return; }
    let k, item;
    if (t.item) [k, item] = [t.kind, t.item];
    else {
      const dim = dimOf(t, e.altKey), spec = t.grid[dim];
      [k, item] = [spec.kind, named(spec, dim === "rows" ? t.ri : t.ci)];
    }
    if (more) pick.toggle(k, [item], ctl.from);
    else if (pick.count(k) === 1 && pick.has(k, item[0])) pick.clear(k);
    else pick.replace(k, [item], ctl.from);
  });
  svg.addEventListener("dblclick", () => { if (ctl.onEnlarge) ctl.onEnlarge(); });
  wrap.addEventListener("keydown", (e) => { if (e.key === "Escape" && (pick.count("run") || pick.count("protein"))) { e.stopPropagation(); pick.clear(); } });
  new ResizeObserver(() => { if (H && wrap.isConnected) paint(); }).observe(wrap);
  return wrap;
}

// -- shared editing helpers -----------------------------------------------------

const clone = (x) => (x === undefined ? undefined : JSON.parse(JSON.stringify(x)));

// JSON with sorted keys (comparing drafts with what was saved).
function stable(x) {
  if (Array.isArray(x)) return `[${x.map(stable).join(",")}]`;
  if (x && typeof x === "object") return `{${Object.keys(x).sort().map((k) => `${JSON.stringify(k)}:${stable(x[k])}`).join(",")}}`;
  return JSON.stringify(x === undefined ? null : x);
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

// Right-click menu: items [{label, onclick, disabled, title, danger, sub: [...]}, "-"].
function contextMenu(x, y, items) {
  document.querySelectorAll(".ctx-menu").forEach((m) => m.remove());
  const close = () => {
    document.querySelectorAll(".ctx-menu").forEach((m) => m.remove());
    document.removeEventListener("mousedown", outside, true);
    document.removeEventListener("keydown", onKey, true);
    window.removeEventListener("blur", close);
  };
  const build = (list) => {
    const menu = h("div", { class: "ctx-menu", role: "menu" });
    for (const it of list) {
      if (it === "-") { menu.append(h("div", { class: "ctx-sep" })); continue; }
      if (!it) continue;
      const el = h("button", {
        class: `ctx-item${it.danger ? " danger" : ""}${it.sub ? " has-sub" : ""}`, role: "menuitem",
        disabled: it.disabled || (it.sub && !it.sub.filter(Boolean).length) || null, title: it.title || null,
        onclick: it.sub ? null : () => { close(); it.onclick(); },
      }, it.label, it.sub ? h("span", { class: "ctx-arrow" }, "›") : null);
      if (it.sub) {
        const open = () => {
          menu.querySelectorAll(":scope > .ctx-menu").forEach((m) => m.remove());
          const sub = build(it.sub);
          menu.append(sub);
          const r = el.getBoundingClientRect(), mr = menu.getBoundingClientRect();
          sub.style.left = `${r.right - mr.left - 2}px`;
          sub.style.top = `${r.top - mr.top - 4}px`;
          const sr = sub.getBoundingClientRect();
          if (sr.right > innerWidth - 4) sub.style.left = `${-sr.width + 2}px`;
          if (sr.bottom > innerHeight - 4) sub.style.top = `${r.top - mr.top - (sr.bottom - innerHeight) - 8}px`;
          return sub;
        };
        el.addEventListener("mouseenter", open);
        el.addEventListener("click", () => { const s = open(); const b = s.querySelector(".ctx-item:not(:disabled)"); if (b) b.focus(); });
        el.addEventListener("keydown", (e) => { if (e.key === "ArrowRight") { e.preventDefault(); el.click(); } });
      } else {
        el.addEventListener("mouseenter", () => menu.querySelectorAll(":scope > .ctx-menu").forEach((m) => m.remove()));
      }
      menu.append(el);
    }
    menu.addEventListener("keydown", (e) => {
      const items = [...menu.querySelectorAll(":scope > .ctx-item:not(:disabled)")];
      const i = items.indexOf(document.activeElement);
      if (e.key === "ArrowDown") { e.preventDefault(); (items[i + 1] || items[0]).focus(); }
      if (e.key === "ArrowUp") { e.preventDefault(); (items[i - 1] || items[items.length - 1]).focus(); }
      if (e.key === "ArrowLeft" && menu.parentElement && menu.parentElement.classList.contains("ctx-menu")) {
        e.preventDefault(); e.stopPropagation();
        const owner = menu.parentElement;
        menu.remove();
        const back = [...owner.querySelectorAll(":scope > .ctx-item.has-sub")][0];
        if (back) back.focus();
      }
    });
    return menu;
  };
  const root = build(items);
  root.style.left = `${x}px`;
  root.style.top = `${y}px`;
  document.body.append(root);
  const r = root.getBoundingClientRect();
  if (r.right > innerWidth - 4) root.style.left = `${Math.max(4, innerWidth - r.width - 4)}px`;
  if (r.bottom > innerHeight - 4) root.style.top = `${Math.max(4, innerHeight - r.height - 4)}px`;
  const outside = (e) => { if (!e.target.closest(".ctx-menu")) close(); };
  const onKey = (e) => { if (e.key === "Escape") { e.preventDefault(); close(); } };
  setTimeout(() => {
    document.addEventListener("mousedown", outside, true);
    document.addEventListener("keydown", onKey, true);
    window.addEventListener("blur", close);
  }, 0);
  const first = root.querySelector(".ctx-item:not(:disabled)");
  if (first) first.focus();
  return { close };
}

// ---------------------------------------------------------------------------
// The tree (mirrors proteomeio/options.py resolve)
// ---------------------------------------------------------------------------

function pioCatalog(spec) {
  const by = {};
  for (const s of [...spec.steps, ...spec.plots]) by[s.id] = s;
  return by;
}

// A step's needs; with params, an optional need its needs_when makes required
// (e.g. Enrichment's comparisons, except for the detected-proteins analysis).
const needsOf = (s, params) => ((s && s.needs) || []).map((n) => {
  const art = n.replace(/\?$/, "");
  const cond = params && ((s.needs_when || {})[art]);
  const val = (k) => (k in params ? params[k] : ((s.fields || []).find((f) => f.key === k) || {}).default);
  const req = cond && Object.entries(cond).every(([k, v]) => (Array.isArray(v) ? v : [v]).includes(val(k)));
  return { art, opt: n.endsWith("?") && !req };
});

// Every parameter of a node, defaults filled in, unknown ones dropped.
function normNode(n, CAT) {
  const s = CAT[n.step];
  const given = n.params || {};
  const params = {};
  for (const f of (s ? s.fields : [])) params[f.key] = f.key in given ? given[f.key] : clone(f.default);
  const out = { step: n.step, parent: n.parent || null, params, skip: !!n.skip };
  if (n.label) out.label = n.label;
  // What was picked in plots and tables to set this step (see recordPick).
  if (Array.isArray(n.picks) && n.picks.length) out.picks = clone(n.picks);
  return out;
}

function normTree(cfg, CAT) {
  const nodes = {};
  for (const [id, n] of Object.entries((cfg && cfg.nodes) || {})) nodes[id] = normNode(n, CAT);
  const order = ((cfg && cfg.order) || []).filter((x) => x in nodes);
  for (const id of Object.keys(nodes)) if (!order.includes(id)) order.push(id);
  const ui = { hidden: [], ...((cfg && cfg.ui) || {}) };
  ui.hidden = (ui.hidden || []).filter((x) => x in nodes);
  return { version: 2, nodes, order, ui };
}

// {T: id -> node (with children, active, providers, missing), order (parents first), root}.
function treeOf(cfg, CAT, mx) {
  const pos = Object.fromEntries(cfg.order.map((x, i) => [x, i]));
  const T = {};
  for (const [id, n] of Object.entries(cfg.nodes)) {
    T[id] = { id, ...n, kind: (CAT[n.step] || {}).kind || "data", children: [] };
  }
  const ids = Object.keys(T).sort((a, b) => (pos[a] ?? 1e9) - (pos[b] ?? 1e9) || a.localeCompare(b));
  for (const id of ids) { const p = T[id].parent; if (p && T[p]) T[p].children.push(id); }
  const root = ids.find((id) => !T[id].parent && T[id].step === "read") || ids.find((id) => !T[id].parent);
  const order = [];
  const stack = root ? [root] : [];
  while (stack.length) { const id = stack.pop(); order.push(id); stack.push(...[...T[id].children].reverse()); }
  for (const id of order) {
    const n = T[id], s = CAT[n.step] || {};
    n.na = !!(s.multiplex && mx === false);
    n.active = !n.skip && !n.na && !(n.kind === "plot" && n.parent && !T[n.parent].active);
    n.providers = {};
    n.missing = [];
    for (const { art, opt } of needsOf(s, n.params || {})) {
      let a = n.parent, got = null;
      while (a) {
        const x = T[a];
        if (x.active && ((CAT[x.step] || {}).provides || []).includes(art)) { got = a; break; }
        a = x.parent;
      }
      n.providers[art] = got;
      if (!got && !opt && n.active) n.missing.push(art);
    }
    if (n.active && s.stream && n.providers.stream && T[n.providers.stream].params.stream !== s.stream) {
      n.missing.push("per-channel analysis");
    }
  }
  return { T, order, root };
}

// The title of the step that makes an artifact (for messages).
const artTitle = (CAT, art) => {
  const s = Object.values(CAT).find((x) => (x.provides || []).includes(art));
  return s ? s.title : art;
};

// ---------------------------------------------------------------------------
// The workspace
// ---------------------------------------------------------------------------

async function viewPioWorkspace({ runId, analysisId, nodeId, interim }, rid) {
  const view = $("#view");
  view.classList.add("wide");
  view.replaceChildren(h("div", { class: "muted" }, h("span", { class: "spinner" }), " Loading…"));
  let specs, run = null, a = null;
  try {
    if (analysisId) a = await api("GET", `/api/pio/${analysisId}?cached=1`);
    specs = await getPioSpec();
    if (runId) run = await api("GET", `/api/runs/${runId}?cached=1`);
    // A live analysis says how far the run it follows has got.
    else if (a && a.kind === "live" && (a.params || {}).run_id)
      run = await api("GET", `/api/runs/${a.params.run_id}?cached=1`).catch(() => null);
  } catch (e) {
    view.replaceChildren(h("div", { class: "callout bad" }, e.message,
      e.code === "not_connected" ? " Connect to the cluster to open analyses (the steps come from its proteomeio)." : ""));
    return;
  }
  if (!current(rid)) return;
  const spec = specs.spec;
  if (!spec.steps || !spec.templates) {
    view.replaceChildren(h("div", { class: "callout bad" },
      "The cluster's proteomeio is older than this UI (no step tree). Update proteomeio on the cluster, then reload."));
    return;
  }
  const CAT = pioCatalog(spec);
  const p = a ? a.params || {} : null;
  const today = new Date().toISOString().slice(0, 10);
  const can = specs.where || { cluster: true, local: false };
  const st = {
    id: a ? a.id : null,
    name: p ? p.name : `${run ? run.name : "analysis"}-${today}`,
    // "cluster": Slurm jobs; "local": this computer, on a copy of the report.
    where: a ? a.where || "cluster" : (!can.cluster && can.local ? "local" : "cluster"),
    out_dir: p ? p.out_dir : "",
    run_id: p ? p.run_id || "" : runId || "",
    resources: { ...specs.resources, ...(p ? p.resources : {}) },
    config: normTree(p && p.config && p.config.nodes ? p.config : spec.templates.labelfree, CAT),
    converted: !!(p && p.converted),
    status: (a && a.status) || {},
    channels: [], runsNote: "", orgdbs: null, tables: {},
    // Run -> the folder its raw file came from (label, full path), for a run's report.
    folders: {}, folderPaths: {}, sources: {},
    sel: null, focusPlot: null, compare: null, via: {}, tab: "params",
    pick: makePick(), pickWhere: "branch", pickStage: "after", pickShow: { run: true, protein: true }, pickTable: {}, openLists: new Set(),
    flowSig: "", outSig: "",
  };
  st.saved = p && p.config && p.config.nodes ? stable(st.config) : null;
  if (!a && st.run_id) {
    // A new analysis of a run: the organism of its FASTA for every step that
    // has one (enrichment, localization & complexes, STRING).
    const org = (await api("GET", `/api/runs/${st.run_id}/organism`).catch(() => ({}))).organism;
    if (org) st.runOrganism = org;
    for (const n of Object.values(st.config.nodes)) setOrganismOf(n, org);
    if (!current(rid)) return;
  }
  const tree = () => st.tree;
  const recompute = () => { st.tree = treeOf(st.config, CAT, isMx()); };
  const statusOf = (id) => (st.status.nodes || []).find((x) => x.id === id) || null;
  const isMx = () => (st.status.multiplexed ?? null) !== null ? !!st.status.multiplexed
    : st.channels.length >= 2 ? true : Object.values(st.config.nodes).some((n) => n.step === "channel_split") ? null : false;
  const rootId = () => tree().root;
  const report = () => (st.config.nodes[rootId()] || { params: {} }).params.report || "";
  const readsInterim = () => /\/interim\/report\.parquet$/.test(report());
  const setReportParam = (v) => { st.config.nodes[rootId()].params.report = v; };
  // What /api/pio/runs needs: the report and the Read step's further reports.
  const runsBody = () => {
    const p = (st.config.nodes[rootId()] || { params: {} }).params;
    return { report: report(), run_id: st.run_id, more_reports: p.more_reports || [], report_label: p.report_label || "", combine: p.combine || "merge" };
  };
  const moreReports = () => ((st.config.nodes[rootId()] || { params: {} }).params.more_reports || []).length > 0;
  const combineMode = () => (st.config.nodes[rootId()] || { params: {} }).params.combine || "merge";
  const active = () => !!st.status.active;
  // A live analysis's job is mostly an automatic update (after each interim
  // report); running by hand stops it and starts one with these settings.
  const replaces = () => active() && !!a && a.kind === "live" && st.status.state !== "fetching";
  const blocked = () => active() && !replaces();
  const nodeDir = (ss) => (ss && ss.dir ? `${st.out_dir}/${ss.dir}` : "");
  const pv = (id, k) => st.config.nodes[id].params[k];
  const isLocal = () => st.where === "local";
  const autoOut = () => {
    const safe = st.name.replace(/[^A-Za-z0-9._-]+/g, "_");
    if (isLocal()) return `${specs.local_dir}/${safe}`;
    const base = report().replace(/\/[^/]*$/, "").replace(/\/(final|interim)$/, "");
    return base ? `${base}/proteomeio/${safe}` : "";
  };
  if (!p && run) st.config.nodes[treeOf(st.config, CAT, null).root].params.report =
    `${run.out_dir}/${interim ? "interim" : "final"}/report.parquet`;
  recompute();
  let outIsAuto = !st.out_dir;
  if (outIsAuto) st.out_dir = autoOut();

  // -- draft bookkeeping --------------------------------------------------------------
  const savedCfg = () => (st.saved ? JSON.parse(st.saved) : null);
  const anyDirty = () => !st.saved || st.saved !== stable(st.config);
  function editedSet() {
    const sv = savedCfg();
    const out = new Set();
    for (const id of Object.keys(st.config.nodes)) {
      const n = st.config.nodes[id], o = sv && sv.nodes[id];
      if (!o || stable({ ...n, label: null, picks: null }) !== stable({ ...o, label: null, picks: null })) out.add(id);
    }
    return out;
  }
  // Nodes that will compute something new: edited, or reading an edited node.
  function affectedSet(edited) {
    const out = new Set();
    for (const id of tree().order) {
      const n = tree().T[id];
      if (edited.has(id) || Object.values(n.providers).some((x) => x && out.has(x))) out.add(id);
    }
    return out;
  }
  function nodeState(id) {
    const n = tree().T[id];
    if (!n) return "missing";
    if (n.skip || (!n.active && !n.na)) return "skipped";
    if (n.na) return "n/a";
    if (n.missing.length) return "invalid";
    const ss = statusOf(id);
    const sv = savedCfg();
    if (!sv || !sv.nodes[id]) return "new";
    if (st.edited.has(id)) return "edited";
    if (st.affected.has(id)) return ss && ss.record ? "affected" : "missing";
    return ss ? ss.state : "missing";
  }
  const refreshDraftState = () => { recompute(); st.edited = editedSet(); st.affected = affectedSet(st.edited); };
  refreshDraftState();

  // -- tree edits (all local until saved) ------------------------------------------------
  const newId = (kind) => {
    const pre = kind === "plot" ? "p" : "n";
    let i = 1;
    while (`${pre}${i}` in st.config.nodes) i++;
    return `${pre}${i}`;
  };
  const insertOrder = (after, id) => {
    const o = st.config.order;
    const at = o.indexOf(after);
    o.splice(at < 0 ? o.length : at + 1, 0, id);
  };
  const subtree = (id) => {
    const out = [], stack = [id];
    while (stack.length) { const x = stack.pop(); out.push(x); stack.push(...[...(tree().T[x] || { children: [] }).children].reverse()); }
    return out;
  };
  const lastIn = (id) => subtree(id).pop();
  // The organism of the nearest step at or above id that has one ("" if none).
  function organismAbove(id) {
    for (let a = id; a && st.config.nodes[a]; a = st.config.nodes[a].parent) {
      const o = (st.config.nodes[a].params || {}).go_organism;
      if (o && o !== "auto") return o;
    }
    return "";
  }

  function addNode(stepId, parent, { insert = false, params = {}, skip = false, label = "" } = {}) {
    const s = CAT[stepId];
    const id = newId(s.kind);
    const n = normNode({ step: stepId, parent, params, skip, label }, CAT);
    if (insert) {
      for (const c of tree().T[parent].children) {
        if (tree().T[c].kind !== "plot") st.config.nodes[c].parent = id;
      }
    }
    st.config.nodes[id] = n;
    insertOrder(s.kind === "plot" ? lastPlot(parent) : parent, id);
    return id;
  }
  const lastPlot = (parent) => {
    const plots = tree().T[parent].children.filter((c) => tree().T[c].kind === "plot");
    return plots.length ? plots[plots.length - 1] : parent;
  };
  function forkNode(id, deep, params) {
    const ids = deep ? subtree(id) : [id];
    const map = {};
    let after = deep ? lastIn(id) : id;
    for (const x of ids) {
      const n = clone(st.config.nodes[x]);
      map[x] = newId(CAT[n.step].kind);
      n.parent = map[n.parent] || n.parent;
      delete n.label;
      st.config.nodes[map[x]] = n;
      insertOrder(after, map[x]);
      after = map[x];
    }
    if (!deep) {
      // A copy of one step keeps its plots (they show its outputs).
      for (const c of tree().T[id].children.filter((c) => tree().T[c].kind === "plot")) {
        const n = clone(st.config.nodes[c]);
        n.parent = map[id];
        const pid = newId("plot");
        st.config.nodes[pid] = n;
        insertOrder(after, pid);
        after = pid;
      }
    }
    Object.assign(st.config.nodes[map[id]].params, params || {});
    return map[id];
  }
  function removeBranch(id) {
    const gone = new Set(subtree(id));
    for (const x of gone) delete st.config.nodes[x];
    st.config.order = st.config.order.filter((x) => !gone.has(x));
    st.config.ui.hidden = st.config.ui.hidden.filter((x) => !gone.has(x));
    return gone;
  }
  function removeStepOnly(id) {
    const n = st.config.nodes[id];
    for (const c of tree().T[id].children) {
      if (tree().T[c].kind === "plot") { delete st.config.nodes[c]; continue; }
      st.config.nodes[c].parent = n.parent;
    }
    delete st.config.nodes[id];
    st.config.order = st.config.order.filter((x) => x in st.config.nodes);
    st.config.ui.hidden = st.config.ui.hidden.filter((x) => x in st.config.nodes);
  }
  // Whether a step's required inputs resolve below parent (parent included).
  function fitsBelow(stepId, parent) {
    const s = CAT[stepId];
    if (s.multiplex && isMx() === false) return false;
    const chain = [];
    for (let a = parent; a; a = tree().T[a].parent) chain.push(a);
    for (const { art, opt } of needsOf(s)) {
      if (opt) continue;
      if (!chain.some((x) => tree().T[x].active && (CAT[tree().T[x].step].provides || []).includes(art))) return false;
    }
    if (s.stream) {
      const split = chain.find((x) => tree().T[x].step === "channel_split" && tree().T[x].active);
      if (split && st.config.nodes[split].params.stream !== s.stream) return false;
      if (!split && isMx() !== null) return false;
    }
    return true;
  }
  function structureChanged(sel) {
    refreshDraftState();
    if (sel !== undefined) st.sel = sel;
    if (!st.sel || !(st.sel in st.config.nodes)) st.sel = rootId();
    remember(st.sel);
    drawAll();
  }

  // -- layout -------------------------------------------------------------------------
  const head = h("div"), notes = h("div");
  const flowBox = h("div", { class: "flow" });
  const flowCol = h("section", { class: "ws-col ws-flow", "aria-label": "Workflow" },
    h("div", { class: "ws-col-head" }, h("span", {}, "Workflow"),
      h("span", { class: "muted small" }, "Right-click a step for more")), flowBox);
  const paramsBox = h("div", { class: "ws-body" }), outBox = h("div", { class: "ws-body" });
  const paramsCol = h("section", { class: "ws-col ws-params", "aria-label": "Parameters" }, paramsBox);
  const outCol = h("section", { class: "ws-col ws-out", "aria-label": "Output" }, outBox);
  // flowCol scrolls itself; the other two columns hold a scroller (the
  // pull indicator sits on the column, over it).
  const tabs = h("div", { class: "ws-tabs seg" });
  // The run's raw files and how far each has got, for an analysis that
  // follows a live run.
  // (Not when the run is no longer in the Runs list.)
  const files = st.run_id && run && ((a && a.kind === "live") || readsInterim())
    ? runFilesPanel(st.run_id, st.id, rid, (d) => {
      if (run) {
        run.summary = { ...(run.summary || {}), active: d.run.active, state: d.run.state, interim: d.run.interim };
        drawHead();
      }
      if (st.reportMissing && (readsInterim() ? d.interim_report : d.final_report)) loadRuns(!st.id);
      // The run finished: this analysis (also the run's final one) now
      // reads the final report; pick that up, keeping unsaved edits.
      if (a && a.kind === "live" && run && run.auto_analysis === a.id && d.run.state === "done"
          && d.final_report && !st.switching) {
        st.switching = true;
        api("GET", `/api/pio/${a.id}?cached=1`).then((r) => {
          if (!current(rid) || r.kind !== "final") { st.switching = false; return; }
          a = r;
          if (anyDirty()) { if (r.report) setReportParam(r.report); refreshDraftState(); drawAll(); }
          else adopt(r);
          toast("The run has finished: this analysis now reads the final report", "ok");
        }).catch(() => { st.switching = false; });
      }
    }) : null;
  const grid = h("div", { class: `ws${files ? " with-files" : ""}` }, files ? files.el : null, flowCol, paramsCol, outCol);
  const log = st.id ? logViewer((q) => `/api/pio/${st.id}/log?${q}`, rid) : null;
  const dl = st.id ? downloadsPanel({ analysis_id: st.id }, rid) : null;
  const jobLog = h("details", { class: "panel ws-joblog" }, h("summary", {}, "Job log"), log ? log.el : null);
  put(view, head, notes, tabs, grid, st.id ? jobLog : null, dl ? dl.el : null);

  function drawTabs() {
    put(tabs, ["params", "output"].map((t) => h("button", {
      class: st.tab === t ? "on" : "", onclick: () => { st.tab = t; grid.dataset.tab = t; drawTabs(); },
    }, t === "params" ? "Parameters" : "Output")));
    grid.dataset.tab = st.tab;
  }

  // -- header -------------------------------------------------------------------------
  function drawHead() {
    const s = st.status;
    const sl = s.slurm || {};
    const running = (s.nodes || []).filter((x) => x.state === "running").map((x) => x.id);
    put(head, h("div", { class: "page-head" },
      h("div", { class: "grow" },
        h("div", { class: "row" },
          h("a", { href: "#/analysis", class: "muted" }, "Analysis"), h("span", { class: "muted" }, "/"),
          h("h1", {}, st.id ? st.name : "New analysis"), st.id ? badge(s.state) : null,
          running.length && s.active ? h("span", { class: "small muted" }, `running ${running.map((x) => tree().T[x] ? CAT[tree().T[x].step].title : x).join(", ")}`) : null),
        h("div", { class: "sub muted small" }, st.id
          ? [s.state === "fetching" ? "Copying the report from the cluster"
            : s.job_id ? (isLocal() ? `Process ${s.job_id} on this computer` : `Slurm job ${s.job_id}`)
            : isLocal() ? "Runs on this computer; no job yet" : "No job yet",
            sl.state ? ` · ${sl.state.toLowerCase()} ${sl.elapsed || ""}${sl.nodes ? ` on ${sl.nodes}` : ""}` : "",
            s.updated_at ? ` · updated ${fmtAgo(s.updated_at)}` : "",
            st.out_dir ? h("span", { class: "mono", title: st.out_dir }, ` · ${st.out_dir}`) : ""]
          : "Choose the report, assign samples, then run the steps.")),
      h("div", { class: "row" },
        h("button", { onclick: save, disabled: !anyDirty() || null, title: "Write the settings to the analysis folder without running anything" },
          anyDirty() && st.id ? "Save*" : "Save"),
        h("button", { class: "primary", disabled: blocked() || null, onclick: (e) => submit({}, e.target),
          title: "Run every step that is not current (hidden branches excepted); current steps are kept"
            + (replaces() ? ". Stops the running update job first." : "") }, "Run all"),
        s.active ? h("button", { class: "danger", onclick: cancel }, "Cancel job") : null,
        h("button", { class: "small", title: "More", onclick: (e) => {
          const r = e.target.getBoundingClientRect();
          contextMenu(r.left, r.bottom + 4, [
            { label: "Rerun everything from the start", disabled: blocked(), onclick: () => confirm("Rerun every step? Current outputs are recomputed.") && submit({ force: true }) },
            st.id ? { label: "Download the analysis folder", onclick: () => dl.start(st.out_dir) } : null,
            st.id ? { label: "Delete outputs no step uses", disabled: active(), onclick: () => collectGarbage(false) } : null,
            (s.legacy || []).length ? { label: "Delete old stage outputs", danger: true, disabled: active(), onclick: () => collectGarbage(true) } : null,
            "-",
            st.id ? { label: "Forget this analysis", danger: true, onclick: forget } : null,
          ]);
        } }, "More ▾"))));
    const legacy = s.legacy || [];
    put(notes,
      liveNote(),
      s.note ? h("div", { class: "callout bad" }, s.note) : null,
      s.state === "failed" ? h("div", { class: "callout bad" }, `The last job ended with problems (exit ${s.exit_code}). Failed steps are marked in the workflow.`) : null,
      s.stage_error && st.id && !(s.version === 1 && st.converted) ? h("div", { class: "callout warn small" }, `Status: ${s.stage_error}`) : null,
      st.converted || legacy.length ? h("div", { class: "callout info small" },
        st.converted ? "This analysis was set up as fixed stages; it is now shown as a workflow with the same settings. Its steps start as not run. " : "",
        legacy.length ? [`Outputs of the old stages (${legacy.join(", ")}) are still in stages/. `,
          h("button", { class: "small", disabled: active() || null, onclick: () => collectGarbage(true) }, "Delete them")] : "") : null,
      envNote);
  }
  let envNote = null;

  // A live analysis (queued with a run) follows the run's interim report.
  function liveNote() {
    if (!a || a.kind !== "live") {
      return [
        st.reportMissing ? h("div", { class: "callout info small" }, "There is no report at ", h("code", {}, report()), " yet",
          readsInterim() ? "; autodiann makes the interim report once enough runs are processed, and this page picks it up by itself." : ".",
          st.runsFromList ? " The run names come from autodiann's list of processed files meanwhile." : "") : null,
        readsInterim() ? h("div", { class: "callout warn small" },
          "This analysis reads an interim report (no match-between-runs), which autodiann replaces as runs are processed.") : null];
    }
    const sm = (run && run.summary) || {}, i = sm.interim || {}, f = sm.files || {};
    const going = sm.active || ["queued", "running"].includes(sm.state);
    // One analysis throughout (it is also the run's final analysis), or a
    // live one with a separate final one (runs from before).
    const single = !!run && run.auto_analysis === a.id;
    return h("div", { class: "callout info small" },
      h("b", {}, "Live analysis. "),
      i.files && !st.reportMissing ? `Interim report of ${i.files}${f.expected ? ` of ${f.expected}` : ""} runs (no match-between-runs), updated ${fmtAgo(i.updated_at)}. `
        : "Waiting for the run's first interim report (made once enough runs are processed); you can set up the steps meanwhile. ",
      going ? `It reruns by itself after each interim update${isLocal() ? " (on this computer, while autodiann-ui is running)" : ""}. You can also run steps by hand at any time (that stops an update still running).`
        : "The run is no longer going. ",
      single ? (going ? " When the run finishes, this analysis switches to the final report (with match-between-runs) and reruns with your settings."
        : " It switches to the final report and reruns once the run's final report is there.")
        : going ? " Changes you save here carry over to the final analysis, which starts when the run finishes." : " This analysis is not updated any more.",
      run && run.auto_analysis && !single ? [" ", h("a", { href: `#/analysis/${run.auto_analysis}` }, "Final analysis →")] : null);
  }

  // -- environment check ------------------------------------------------------------------
  const checkEnv = async () => {
    try {
      const env = await api("POST", "/api/pio/check", { where: st.where });
      if (!current(rid)) return;
      st.orgdbs = env.orgdbs;
      envNote = env.problems.length
        ? h("div", { class: "callout bad" }, h("b", {}, `The ${isLocal() ? "local" : "cluster"} environment can't run proteomeio yet:`),
          h("ul", {}, env.problems.map((x) => h("li", {}, x))),
          h("div", { class: "small", style: "margin-top:6px" }, "Env: ", h("code", {}, env.env_path || "not found"),
            ". You can set everything up now and run once it's fixed."))
        : null;
      drawHead();
    } catch (e) {
      envNote = h("div", { class: "callout bad" }, e.message);
      drawHead();
    }
  };
  checkEnv();

  // -- flowchart ----------------------------------------------------------------------
  const fmtParam = (s, k, v) => {
    const f = s.fields.find((x) => x.key === k);
    if (!f) return String(v ?? "");
    if (v === null || v === undefined || v === "") return f.placeholder || (f.optional ? "auto" : "not set");
    if (f.type === "path") return v.split("/").pop();
    if (f.type === "enum") return ((f.labels && f.labels[v]) || v).replace(/ \(.*\)$/, "");
    if (f.type === "bool") return v ? "yes" : "no";
    if (f.type === "samples") {
      const inc = v.filter((x) => x.include);
      const conds = new Set(inc.map((x) => x.condition).filter((c) => c && c !== "unknown"));
      return `${inc.length}/${v.length} runs, ${conds.size} condition${conds.size === 1 ? "" : "s"}`;
    }
    if (f.type === "rna_samples") {
      const inc = v.filter((x) => x.include);
      const conds = new Set(inc.map((x) => x.condition).filter(Boolean));
      const matched = inc.filter((x) => x.run).length;
      return `${inc.length}/${v.length} samples, ${conds.size} condition${conds.size === 1 ? "" : "s"}, ${matched} matched`;
    }
    if (Array.isArray(v) && v.length > 4) return `${v.length} entries`;
    if (Array.isArray(v)) return v.length ? v.join(f.type === "lines" ? "; " : " ") : f.placeholder || "none";
    return typeof v === "number" ? fmtCell(v) : String(v);
  };
  const shortText = (id) => {
    const n = st.config.nodes[id], s = CAT[n.step];
    if (!s || !s.short) return "";
    if (n.step === "samples" && n.params.samples === null) return "every run, one batch, no conditions";
    return s.short.replace(/\{(\w+)\}/g, (_, k) => fmtParam(s, k, n.params[k]));
  };
  // Parameters in which a node differs from its siblings of the same step.
  function diffChips(id) {
    const n = tree().T[id];
    if (!n.parent) return [];
    const sibs = tree().T[n.parent].children.filter((c) => c !== id && st.config.nodes[c].step === n.step);
    if (!sibs.length) return [];
    const s = CAT[n.step], out = [];
    const mine = st.config.nodes[id];
    if (sibs.some((c) => !!st.config.nodes[c].skip !== !!mine.skip)) out.push(mine.skip ? "skipped" : "on");
    for (const f of s.fields) {
      if (f.hidden) continue;
      const v = stable(mine.params[f.key]);
      if (sibs.some((c) => stable(st.config.nodes[c].params[f.key]) !== v)) {
        if (!fieldVisible(f, mine.params)) continue;  // does not apply to this node
        out.push(f.type === "samples" ? "own samples table" : f.type === "rna_samples" ? "own RNA samples table" : `${f.label || f.key}: ${fmtParam(s, f.key, mine.params[f.key])}`);
      }
    }
    return out;
  }
  const stateClass = (state) => `st-${state.replace("/", "")}`;

  function nodeBox(id) {
    const n = tree().T[id], s = CAT[n.step] || { title: n.step, fields: [] };
    const state = nodeState(id);
    const ss = statusOf(id);
    const chips = diffChips(id);
    const sel = st.sel === id;
    const recPlots = ss && ss.record && ss.record.manifest ? ss.record.manifest.plots : [];
    const plots = n.children.filter((c) => tree().T[c].kind === "plot");
    const canSkip = s.skip !== "required" && n.parent;
    const stop = (fn) => (e) => { e.stopPropagation(); fn(e); };
    const icons = [
      ...recPlots.map((pl) => h("button", {
        class: "fc-plot builtin", title: `${pl.title} (drawn by this step)`,
        onclick: stop(() => { st.focusPlot = pl.file; if (st.sel === id) drawOutput(true); else select(id); }),
      }, "▤")),
      ...plots.map((pid) => {
        const ps = CAT[st.config.nodes[pid].step] || { title: st.config.nodes[pid].step, icon: "?" };
        const pst = nodeState(pid);
        return h("button", {
          class: `fc-plot ${stateClass(pst)}${st.sel === pid ? " sel" : ""}${tree().T[pid].skip ? " skip" : ""}`,
          title: `${ps.title} — ${(NODE_STATE[pst] || [pst])[0]}`, "data-id": pid, "aria-pressed": st.sel === pid ? "true" : "false",
          onclick: stop(() => select(pid)),
          oncontextmenu: (e) => { e.preventDefault(); e.stopPropagation(); select(pid); plotMenu(pid, e.clientX, e.clientY); },
          onkeydown: (e) => {
            e.stopPropagation();
            if (e.key === "ContextMenu" || (e.shiftKey && e.key === "F10")) { e.preventDefault(); const r = e.target.getBoundingClientRect(); plotMenu(pid, r.left, r.bottom); }
          },
        }, pst === "running" ? h("span", { class: "spinner" }) : ps.icon || "•");
      }),
    ];
    const box = h("div", {
      class: `fc-node ${stateClass(state)}${sel ? " sel" : ""}${n.skip ? " skip" : ""}${n.na ? " na" : ""}`,
      tabindex: 0, "aria-label": `${s.title}${n.label ? ` (${n.label})` : ""}: ${(NODE_STATE[state] || [state])[0]}`,
      "aria-current": sel ? "true" : null, "data-id": id,
      title: n.missing.length ? `Needs ${n.missing.map((x) => artTitle(CAT, x)).join(", ")} above it` : s.desc || null,
      onclick: () => select(id),
      oncontextmenu: (e) => { e.preventDefault(); select(id); nodeMenu(id, e.clientX, e.clientY); },
      onkeydown: (e) => {
        if (e.target !== box) return;
        if (e.key === "Enter" || e.key === " ") { e.preventDefault(); select(id); }
        if (e.key === "ContextMenu" || (e.shiftKey && e.key === "F10")) {
          e.preventDefault();
          const r = box.getBoundingClientRect();
          nodeMenu(id, r.left + 20, r.bottom - 4);
        }
        if (e.key === "ArrowDown" || e.key === "ArrowUp") {
          e.preventDefault();
          const t = e.key === "ArrowDown" ? nextNode(id) : prevNode(id);
          if (t) { select(t); focusNode(t); }
        }
      },
    },
    h("div", { class: "fc-head" },
      canSkip && !(ss && ss.record) ? h("input", {
        type: "checkbox", class: "fc-toggle", checked: !n.skip, title: n.skip ? "Skipped: tick to turn on" : "On: untick to skip",
        "aria-label": `${s.title} on`, onclick: (e) => e.stopPropagation(),
        onchange: (e) => { st.config.nodes[id].skip = !e.target.checked; structureChanged(); },
      }) : null,
      h("span", { class: "fc-title" }, s.title),
      state === "running" ? h("span", { class: "spinner", title: ss && ss.running_old ? "Running with the settings the job started with (stale when it finishes)" : "Running" }) : h("span", { class: `fc-state ${stateClass(state)}` }, (NODE_STATE[state] || [state])[0])),
    n.label ? h("div", { class: "fc-label" }, n.label) : null,
    !n.skip ? h("div", { class: "fc-short", title: shortText(id) }, shortText(id)) : h("div", { class: "fc-short" }, s.skip === "off" ? "left out" : "skipped: data passes through"),
    chips.length ? h("div", { class: "fc-chips" }, chips.slice(0, 3).map((c) => h("span", { class: "fc-chip", title: c }, c)),
      chips.length > 3 ? h("span", { class: "fc-chip", title: chips.slice(3).join("\n") }, `+${chips.length - 3}`) : null) : null,
    icons.length ? h("div", { class: "fc-plots", role: "group", "aria-label": `Plots of ${s.title}` }, icons) : null);
    return h("div", { class: "fc-unit" }, box);
  }

  const hiddenSet = () => new Set(st.config.ui.hidden || []);
  function branchEl(id) {
    const n = tree().T[id];
    if (hiddenSet().has(id)) {
      const count = subtree(id).filter((x) => tree().T[x].kind !== "plot").length;
      return h("div", { class: "fc-branch" }, h("button", {
        class: "fc-hidden", title: "Show this branch",
        onclick: () => { st.config.ui.hidden = st.config.ui.hidden.filter((x) => x !== id); structureChanged(); },
        oncontextmenu: (e) => { e.preventDefault(); nodeMenu(id, e.clientX, e.clientY); },
      }, `▸ ${n.label || CAT[n.step].title} branch hidden (${count} step${count > 1 ? "s" : ""}, outputs kept)`));
    }
    const kids = n.children.filter((c) => tree().T[c].kind !== "plot");
    const wrap = h("div", { class: "fc-branch" }, nodeBox(id));
    if (kids.length === 1) wrap.append(h("div", { class: "fc-link" }), branchEl(kids[0]));
    else if (kids.length > 1) {
      wrap.append(h("div", { class: "fc-link" }), h("div", { class: "fc-fork" }, kids.map((c) => h("div", { class: "fc-arm" }, branchEl(c)))));
    }
    return wrap;
  }

  function drawFlow() {
    const sx = flowCol.scrollLeft, sy = flowCol.scrollTop;
    put(flowBox, tree().root ? branchEl(tree().root) : h("div", { class: "muted" }, "No steps."));
    flowCol.scrollLeft = sx;
    flowCol.scrollTop = sy;
  }
  const focusNode = (id) => {
    const el = flowBox.querySelector(`[data-id="${id}"]`);
    if (el) { el.focus({ preventScroll: true }); el.scrollIntoView({ block: "nearest", inline: "nearest" }); }
  };

  // -- navigation along the branch -------------------------------------------------------------
  const dataOf = (id) => (tree().T[id] && tree().T[id].kind === "plot" ? tree().T[id].parent : id);
  function prevNode(id) {
    const d = dataOf(id);
    if (d !== id) return d;
    return tree().T[d] ? tree().T[d].parent : null;
  }
  function nextNode(id) {
    const d = dataOf(id);
    const kids = (tree().T[d] ? tree().T[d].children : []).filter((c) => tree().T[c].kind !== "plot" && !hiddenSet().has(c));
    if (!kids.length) return null;
    return kids.includes(st.via[d]) ? st.via[d] : kids[0];
  }
  // Remember the way down to a node, so moving back down follows the same branch.
  function remember(id) {
    for (let c = dataOf(id), p = tree().T[c] && tree().T[c].parent; p; c = p, p = tree().T[p].parent) st.via[p] = c;
  }
  function select(id) {
    if (!id || !(id in st.config.nodes)) return;
    const changed = st.sel !== id;
    st.sel = id;
    if (changed) st.compare = null;
    remember(id);
    if (st.id) history.replaceState(null, "", `#/analysis/${st.id}/${id}`);
    flowBox.querySelectorAll(".fc-node.sel").forEach((x) => { x.classList.remove("sel"); x.removeAttribute("aria-current"); });
    flowBox.querySelectorAll(".fc-plot.sel").forEach((x) => { x.classList.remove("sel"); x.setAttribute("aria-pressed", "false"); });
    flowBox.querySelectorAll(`.fc-node[data-id="${id}"]`).forEach((x) => { x.classList.add("sel"); x.setAttribute("aria-current", "true"); });
    flowBox.querySelectorAll(`.fc-plot[data-id="${id}"]`).forEach((x) => { x.classList.add("sel"); x.setAttribute("aria-pressed", "true"); });
    if (changed) { drawParams(); drawOutput(true); paramsBox.scrollTop = 0; outBox.scrollTop = 0; }
    else if (st.focusPlot) drawOutput(true);
  }

  // Scrolling well past the top or bottom of a panel moves up or down the branch.
  function overscroll(col, scroller) {
    const THRESH = 260;
    const ind = h("div", { class: "pull", hidden: true }, h("div", { class: "pull-bar" }), h("span", {}));
    col.append(ind);
    let acc = 0, dir = 0, timer = null, touchY = null, quietUntil = 0;
    const reset = () => { acc = 0; dir = 0; ind.hidden = true; };
    const feed = (dy) => {
      // After a move, the rest of the same scroll gesture does not move again.
      if (Date.now() < quietUntil) { quietUntil = Date.now() + 250; return; }
      const atTop = scroller.scrollTop <= 0;
      const atBot = scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 2;
      const d = Math.sign(dy);
      if (!d || !((d < 0 && atTop) || (d > 0 && atBot))) { reset(); return; }
      const target = d < 0 ? prevNode(st.sel) : nextNode(st.sel);
      if (!target) { reset(); return; }
      if (d !== dir) { acc = 0; dir = d; }
      acc += Math.abs(dy);
      const s = CAT[st.config.nodes[target].step];
      ind.hidden = false;
      ind.className = `pull ${d < 0 ? "top" : "bottom"}`;
      ind.lastChild.textContent = `${d < 0 ? "↑" : "↓"} ${s.title}${st.config.nodes[target].label ? ` (${st.config.nodes[target].label})` : ""}`;
      ind.firstChild.style.width = `${Math.min(100, (acc / THRESH) * 100)}%`;
      clearTimeout(timer);
      timer = setTimeout(reset, 450);
      if (acc >= THRESH) {
        reset();
        quietUntil = Date.now() + 600;
        select(target);
        focusNode(target);
      }
    };
    scroller.addEventListener("wheel", (e) => feed(e.deltaMode === 1 ? e.deltaY * 16 : e.deltaY), { passive: true });
    scroller.addEventListener("touchstart", (e) => { touchY = e.touches[0].clientY; }, { passive: true });
    scroller.addEventListener("touchmove", (e) => {
      if (touchY === null) return;
      const y = e.touches[0].clientY;
      feed((touchY - y) * 2);
      touchY = y;
    }, { passive: true });
    scroller.addEventListener("touchend", () => { touchY = null; }, { passive: true });
  }
  overscroll(paramsCol, paramsBox);
  overscroll(outCol, outBox);

  // -- context menus -----------------------------------------------------------------
  // A new step whose parameters make it need what nothing above provides
  // (e.g. Enrichment's up / down lists without a DE step) switches those
  // parameters to a choice that doesn't (all detected proteins).
  function withoutUnmetNeeds(nid) {
    const n = st.config.nodes[nid], s = CAT[n.step] || {};
    for (const [art, cond] of Object.entries(s.needs_when || {})) {
      let has = false;
      for (let a = n.parent; a && !has; a = tree().T[a].parent) has = tree().T[a].active && ((CAT[tree().T[a].step] || {}).provides || []).includes(art);
      if (has) continue;
      for (const [k, v] of Object.entries(cond)) {
        const f = (s.fields || []).find((x) => x.key === k);
        const alt = f && (f.choices || []).find((c) => !(Array.isArray(v) ? v : [v]).includes(c));
        if (alt !== undefined) n.params[k] = alt;
      }
    }
  }
  function addMenus(id) {
    const steps = spec.steps.filter((s) => s.id !== "read" && !s.retired && fitsBelow(s.id, id));
    const plots = spec.plots.filter((s) => fitsBelow(s.id, id));
    const hasKids = tree().T[id].children.some((c) => tree().T[c].kind !== "plot");
    const onAdd = (sid, insert) => () => {
      const nid = addNode(sid, id, { insert });
      // The step, the steps it brings along, and their default plots.
      if (CAT[sid].kind !== "plot") {
        let at = nid;
        for (const f of [sid, ...(CAT[sid].follow || [])]) {
          if (f !== sid) { recompute(); at = addNode(f, at); }
          setOrganismOf(st.config.nodes[at], st.runOrganism || organismAbove(id));
          withoutUnmetNeeds(at);
          recompute();
          for (const pl of spec.plots) if ((pl.attach || []).includes(f)) addNode(pl.id, at);
        }
      }
      structureChanged(nid);
      focusNode(nid);
    };
    return [
      { label: hasKids ? "Insert step below" : "Add step below", sub: steps.map((s) => ({ label: s.title, title: s.desc, onclick: onAdd(s.id, hasKids) })) },
      hasKids ? { label: "Add a branch below", title: "A new step beside the ones below this", sub: steps.map((s) => ({ label: s.title, title: s.desc, onclick: onAdd(s.id, false) })) } : null,
      { label: "Add plot", sub: plots.map((s) => ({ label: s.title, title: s.desc || null, onclick: onAdd(s.id, false) })) },
    ];
  }
  function nodeMenu(id, x, y) {
    const n = tree().T[id], s = CAT[n.step];
    const isRoot = !n.parent;
    const sibs = isRoot ? [] : tree().T[n.parent].children.filter((c) => c !== id && st.config.nodes[c].step === n.step);
    const hidden = hiddenSet().has(id);
    contextMenu(x, y, [
      { label: "Run this step", disabled: blocked() || !n.active, onclick: () => submit({ nodes: [id] }) },
      { label: "Run everything up to here", disabled: blocked() || !n.active, onclick: () => submit({ through: id }) },
      "-",
      ...addMenus(id),
      "-",
      !isRoot ? { label: "Fork here", title: "Copy this step and the steps below it as a new branch, to try other settings", onclick: () => { const c = forkNode(id, true); structureChanged(c); focusNode(c); } } : null,
      !isRoot ? { label: "Fork this step only", title: "A copy of this step beside it, with nothing below", onclick: () => { const c = forkNode(id, false); structureChanged(c); focusNode(c); } } : null,
      s.skip !== "required" && !isRoot ? { label: n.skip ? "Turn on" : "Skip", onclick: () => { st.config.nodes[id].skip = !n.skip; structureChanged(); } } : null,
      !isRoot ? { label: n.label ? "Rename branch…" : "Name branch…", onclick: () => renameBranch(id) } : null,
      sibs.length ? { label: "Compare with", sub: sibs.map((c) => ({ label: `${st.config.nodes[c].label || c}: ${diffChips(c).join(", ") || "same settings"}`, onclick: () => { st.compare = c; st.tab = "output"; drawTabs(); drawOutput(true); } })) } : null,
      "-",
      !isRoot ? { label: hidden ? "Show branch" : "Hide branch", title: "Fold this step and everything below it away; outputs stay on the cluster", onclick: () => {
        st.config.ui.hidden = hidden ? st.config.ui.hidden.filter((x) => x !== id) : [...st.config.ui.hidden, id];
        structureChanged(hidden ? id : n.parent);
      } } : null,
      !isRoot && tree().T[id].children.some((c) => tree().T[c].kind !== "plot") ? { label: "Remove this step only", title: "The steps below attach to the step above", onclick: () => { removeStepOnly(id); structureChanged(n.parent); } } : null,
      !isRoot ? { label: "Delete branch…", danger: true, title: "Delete this step, everything below it, and their outputs", onclick: () => deleteBranch(id) } : null,
    ]);
  }
  function plotMenu(pid, x, y) {
    const n = tree().T[pid];
    contextMenu(x, y, [
      { label: "Draw this plot", disabled: blocked() || !n.active, onclick: () => submit({ nodes: [pid] }) },
      { label: n.skip ? "Turn on" : "Skip", onclick: () => { st.config.nodes[pid].skip = !n.skip; structureChanged(); } },
      { label: "Duplicate plot", title: "A second copy, e.g. with other axis limits", onclick: () => { const c = forkNode(pid, false); structureChanged(c); } },
      { label: "Delete plot", danger: true, onclick: () => { removeBranch(pid); structureChanged(n.parent); } },
    ]);
  }
  function renameBranch(id) {
    const v = prompt("Branch name (shown in the workflow):", st.config.nodes[id].label || "");
    if (v === null) return;
    if (v.trim()) st.config.nodes[id].label = v.trim(); else delete st.config.nodes[id].label;
    structureChanged();
  }
  async function deleteBranch(id) {
    const ids = new Set(subtree(id));
    const steps = [...ids].filter((x) => tree().T[x].kind !== "plot").length;
    const keep = new Set((st.status.nodes || []).filter((x) => !ids.has(x.id) && x.dir).map((x) => x.dir));
    const dirs = [...new Set((st.status.nodes || []).filter((x) => ids.has(x.id) && x.dir && !keep.has(x.dir)).map((x) => x.dir))];
    const parent = tree().T[id].parent;
    const go = async (deleteFiles) => {
      m.close();
      removeBranch(id);
      structureChanged(parent);
      if (!st.id) return;
      if (!(await save())) return;
      if (deleteFiles && dirs.length) await collectGarbage(false, true);
    };
    const m = modal(`Delete ${CAT[tree().T[id].step].title}${tree().T[id].label ? ` (${tree().T[id].label})` : ""}?`,
      h("div", {},
        h("p", {}, `This removes ${steps} step${steps > 1 ? "s" : ""} (and their plots) from the workflow.`),
        dirs.length ? h("p", {}, `${dirs.length} output folder${dirs.length > 1 ? "s are" : " is"} used only by this branch and can be deleted from the cluster:`) : h("p", { class: "muted" }, "No outputs on the cluster belong only to this branch."),
        dirs.length ? h("ul", { class: "small mono", style: "max-height:160px;overflow:auto" }, dirs.map((d) => h("li", {}, d))) : null,
        h("p", { class: "muted small" }, "To keep it out of sight without deleting anything, hide the branch instead.")),
      [h("button", { onclick: () => m.close() }, "Cancel"),
        h("button", { onclick: () => { m.close(); st.config.ui.hidden = [...st.config.ui.hidden, id]; structureChanged(parent); } }, "Hide instead"),
        dirs.length && st.id ? h("button", { onclick: () => go(false) }, "Remove, keep files") : null,
        h("button", { class: "danger solid", disabled: active() && dirs.length ? true : null, title: active() ? "A job is running; delete outputs once it ends" : null,
          onclick: () => go(true) }, dirs.length && st.id ? "Delete with outputs" : "Remove")]);
  }
  async function collectGarbage(legacy, quiet) {
    if (!st.id) return;
    if (anyDirty() && !(await save())) return;
    if (!quiet && !confirm(legacy ? "Delete the outputs of the old stages (stages/)? This cannot be undone."
      : "Delete every output folder that no step of the saved workflow uses? This cannot be undone.")) return;
    const r = await attempt(() => api("POST", `/api/pio/${st.id}/gc`, { legacy: !!legacy }), "Delete outputs");
    if (r && current(rid)) {
      toast(`Deleted ${r.removed.length} folder${r.removed.length === 1 ? "" : "s"}`, "ok");
      st.converted = false;
      adopt(r);
    }
  }

  // -- parameters panel ---------------------------------------------------------------
  const nearestSamples = (id) => {
    for (let a = id; a; a = tree().T[a].parent) if (st.config.nodes[a].step === "samples") return a;
    return null;
  };
  const conditionsAt = (id) => {
    const sid = nearestSamples(id);
    const rows = (sid && st.config.nodes[sid].params.samples) || [];
    return [...new Set(rows.filter((x) => x.include && x.condition && x.condition !== "unknown").map((x) => x.condition))].sort();
  };
  const turnoverOn = () => Object.values(tree().T).some((n) => n.step === "turnover_fit" && n.active);

  // Edit one parameter of the selected node: update the draft and the views
  // that show it (the parameter panel itself only when fields depend on it).
  // The Read step's further reports changed (on leaving the field): runs
  // again from every report; merging separate searches turns normalisation on
  // (DIA-NN normalised each search on its own).
  const READS_KEYS = ["more_reports", "combine", "report_label"];
  function reportsChanged() {
    if (moreReports() && combineMode() === "merge") {
      const off = Object.values(st.config.nodes).filter((n) => n.step === "normalize" && n.skip);
      if (off.length && !st.normalizeAsked) {
        for (const n of off) n.skip = false;
        st.normalizeAsked = true;
        toast("Merging separate searches: Normalisation turned on (each search was normalised by DIA-NN on its own)");
      }
    }
    loadRuns(true);
  }
  function setParam(id, k, v, redraw) {
    st.config.nodes[id].params[k] = v;
    refreshDraftState();
    drawHead();
    drawFlow();
    if (redraw) afterPointer(() => { if (st.sel === id) redrawParams(); });
    drawOutputHeader();
  }

  function fieldInput(id, f) {
    const vals = st.config.nodes[id].params;
    const v = vals[f.key];
    const set = (x, redraw) => setParam(id, f.key, x, redraw);
    if (f.type === "bool") return h("label", { class: "check" },
      h("input", { type: "checkbox", checked: !!v, onchange: (e) => set(e.target.checked, true) }), h("span", { class: "small" }, f.label));
    if (f.type === "enum" || f.type === "condition") {
      const choices = () => {
        if (f.type !== "condition") return f.choices;
        const c = ["", ...conditionsAt(id)];
        return vals[f.key] && !c.includes(vals[f.key]) ? [...c, vals[f.key]] : c;
      };
      const fill = (sel) => {
        sel.replaceChildren(...choices().map((c) => h("option", { value: c }, (f.labels && f.labels[c]) || c || "(choose)")));
        sel.value = vals[f.key] ?? "";
      };
      const sel = h("select", { onchange: (e) => { set(e.target.value, true); if (id === rootId() && READS_KEYS.includes(f.key)) reportsChanged(); },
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
    if (f.type === "list" && (v || []).length > 20) {
      const key = `${id}:${f.key}`;
      const open = st.openLists.has(key);
      return h("div", {},
        h("div", { class: "row small" }, h("span", {}, `${v.length} entries`),
          h("button", { class: "small", onclick: () => { open ? st.openLists.delete(key) : st.openLists.add(key); redrawParams(); } }, open ? "Hide" : "Show / edit"),
          h("button", { class: "small link", onclick: () => set([], true) }, "Clear")),
        open ? h("textarea", { rows: 8, class: "mono", style: "margin-top:6px",
          oninput: (e) => set(e.target.value.split(/[\s,]+/).filter(Boolean)) }, v.join("\n")) : null);
    }
    if (f.type === "lines") {
      return h("textarea", { rows: 3, class: "mono", placeholder: f.placeholder || "",
        oninput: (e) => set(e.target.value.split("\n").map((x) => x.trim()).filter(Boolean)),
        onchange: id === rootId() && READS_KEYS.includes(f.key) ? () => reportsChanged() : null }, (v || []).join("\n"));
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
      onchange: f.key === "contam_keywords" ? () => st.drawSampleRows && afterPointer(st.drawSampleRows)
        : id === rootId() && READS_KEYS.includes(f.key) ? () => reportsChanged() : null });
    if (f.type !== "path") return input;
    return h("div", { class: "inline" }, input, h("button", { onclick: async () => {
      const path = await pickPath({ title: f.label, mode: "file", start: (input.value || "~").replace(/\/[^/]*$/, "") || "~" });
      if (path) { input.value = path; set(path); }
    } }, "Browse…"));
  }

  function fieldsBlock(id, skip) {
    const n = st.config.nodes[id], s = CAT[n.step];
    const vals = n.params;
    const show = s.fields.filter((f) => !f.hidden && f.type !== "samples" && f.type !== "rna_samples" && f.type !== "mapping"
      && !(skip || []).includes(f.key) && (!f.multiplex || isMx() !== false) && fieldVisible(f, vals));
    const field = (f) => h("div", { class: `field${f.type === "path" || f.type === "lines" ? " wide" : ""}` },
      f.type === "bool" ? null : h("label", { class: "name", style: "font-family:inherit" }, f.label),
      fieldInput(id, f),
      f.help ? h("div", { class: "help" }, f.help) : null);
    const basic = show.filter((f) => !f.advanced), adv = show.filter((f) => f.advanced);
    if (!basic.length && !adv.length) return null;
    return [
      basic.length ? h("div", { class: "fields one" }, basic.map(field)) : null,
      adv.length ? h("details", { style: "margin-top:10px" }, h("summary", { class: "small muted", style: "cursor:pointer" }, `Advanced (${adv.length})`),
        h("div", { class: "fields one", style: "margin-top:10px" }, adv.map(field))) : null,
    ];
  }

  // Analysis-level settings (shown with the Read report step).
  function setupBlock(id) {
    const nameIn = h("input", { type: "text", value: st.name, disabled: st.id ? true : null });
    const reportIn = h("input", { type: "text", class: "mono", value: report(), placeholder: "/path/to/report.parquet" });
    const outIn = h("input", { type: "text", class: "mono", value: st.out_dir, disabled: st.id ? true : null });
    const setReport = (v) => {
      setReportParam(v);
      if (outIsAuto && !st.id) outIn.value = st.out_dir = autoOut();
      refreshDraftState();
      drawHead();
      drawFlow();
    };
    nameIn.addEventListener("input", () => { st.name = nameIn.value.trim(); if (outIsAuto) outIn.value = st.out_dir = autoOut(); drawHead(); });
    reportIn.addEventListener("input", () => setReport(reportIn.value.trim()));
    reportIn.addEventListener("change", () => loadRuns(true));
    outIn.addEventListener("input", () => { st.out_dir = outIn.value.trim(); outIsAuto = false; });
    const runSel = h("select", { onchange: () => {
      const r = (S.runsCache || []).find((x) => x.id === runSel.value);
      st.run_id = r ? r.id : "";
      if (!r) return;
      if (!st.id && !p) { nameIn.value = st.name = `${r.name}-${today}`; }
      reportIn.value = `${r.out_dir}/final/report.parquet`;
      setReport(reportIn.value);
      loadRuns(true);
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
    const r = st.resources;
    const res = (k, label) => h("div", { class: "field" }, h("label", { class: "name", style: "font-family:inherit" }, label),
      h("input", { type: "text", class: "mono", value: r[k] ?? "", oninput: (e) => { r[k] = e.target.value.trim(); } }));
    // Where it runs; fixed once saved (the outputs live there).
    const whereSel = h("select", { disabled: st.id ? true : null, onchange: () => {
      st.where = whereSel.value;
      if (outIsAuto) outIn.value = st.out_dir = autoOut();
      checkEnv();
      drawParams();
    } },
      h("option", { value: "cluster", disabled: can.cluster || st.where === "cluster" ? null : true }, "On the cluster (Slurm jobs)"),
      h("option", { value: "local", disabled: can.local || st.where === "local" ? null : true }, "On this computer"));
    whereSel.value = st.where;
    return h("div", {},
      h("div", { class: "fields one" },
        h("div", { class: "field" }, h("label", { class: "name", style: "font-family:inherit" }, "Analysis name"), nameIn),
        h("div", { class: "field" }, h("label", { class: "name", style: "font-family:inherit" }, "Run"), whereSel,
          h("div", { class: "help" }, isLocal()
            ? "Each run copies the report from the cluster into the output folder's input/ (only when it has changed), then runs proteomeio here."
            : can.local ? "Or on this computer, on a copy of the report." : "Set a proteomeio directory on this computer in Settings to run here instead.")),
        h("div", { class: "field" }, h("label", { class: "name", style: "font-family:inherit" }, "From run"), runSel,
          h("div", { class: "help" }, "Fills in the run's final report.")),
        h("div", { class: "field wide" }, h("label", { class: "name", style: "font-family:inherit" }, "DIA-NN report"),
          h("div", { class: "inline" }, reportIn, h("button", { onclick: async () => {
            const path = await pickPath({ title: "Choose report.parquet", mode: "file", start: report().replace(/\/[^/]*$/, "") || "~" });
            if (path) { reportIn.value = path; runSel.value = st.run_id = ""; setReport(path); loadRuns(true); }
          } }, "Browse…")),
          h("div", { class: "help" }, "Changing it makes every step stale.")),
        h("div", { class: "field wide" }, h("label", { class: "name", style: "font-family:inherit" }, isLocal() ? "Output folder on this computer" : "Output folder"),
          st.id || isLocal() ? outIn : h("div", { class: "inline" }, outIn, h("button", { onclick: async () => {
            const path = await pickPath({ title: "Choose the output folder", mode: "dir", start: st.out_dir.replace(/\/[^/]*$/, "") || "~" });
            if (path) { outIn.value = path; st.out_dir = path; outIsAuto = false; }
          } }, "Browse…")),
          h("div", { class: "help" }, st.id ? "Fixed once saved: the outputs live here." : "Settings, outputs and job logs are written here."))),
      isLocal() ? null : h("details", { style: "margin-top:12px" }, h("summary", { class: "small muted", style: "cursor:pointer" }, "Slurm job resources"),
        h("div", { class: "fields one", style: "margin-top:10px" },
          res("partition", "Partition"), res("cpus", "CPUs"), res("mem", "Memory"), res("time", "Time limit")),
        h("div", { class: "help muted small" }, "Used by every job of this analysis.")),
      h("h3", { style: "margin:18px 0 8px" }, "Report filter"));
  }

  // -- samples (the samples step) ---------------------------------------------------------
  const excludedBy = (r) => (pv(rootId(), "contam_keywords") || []).find((k) => r.includes(k));
  // Raw-data folders: kept from /api/pio/runs. With runs from two or more
  // folders a new samples table starts with one batch per folder.
  const keepFolders = (res) => { st.folders = res.folder_labels || {}; st.folderPaths = res.folders || {}; st.sources = res.sources || {}; };
  // The report(s) each run is in, with further reports (Read step).
  const nSources = () => new Set(Object.values(st.sources || {}).flatMap((x) => x.split(","))).size;
  const nFolders = () => new Set(Object.values(st.folders)).size;
  // Distinct runs from several reports start with one batch per report.
  const newSampleRow = (r) => ({ run: r, include: true,
    batch: nSources() >= 2 && combineMode() === "distinct" && st.sources[r] ? st.sources[r]
      : nFolders() >= 2 && st.folders[r] ? st.folders[r] : "all",
    condition: "unknown", time: null });

  // Run names and channels from the report. fill: (re)build the samples
  // tables still without one, keeping what is set for runs already in them.
  async function loadRuns(fill) {
    if (!report().startsWith("/")) return;
    const res = await attempt(() => api("POST", "/api/pio/runs", runsBody()), "Runs");
    if (!res || !current(rid)) return;
    st.reportMissing = !!res.missing;
    st.runsFromList = !!res.missing && res.runs.length > 0;
    st.channels = res.channels;
    keepFolders(res);
    st.runsNote = res.note || ((res.missing_reports || []).length ? `Not found: ${res.missing_reports.join(", ")}` : "");
    const mx = res.channels.length >= 2;
    const hasSplit = Object.values(st.config.nodes).some((n) => n.step === "channel_split");
    // Without the report it is not known yet whether it is multiplexed.
    if (res.missing) { /* keep the workflow as it is */ }
    else if (mx && !hasSplit) adaptTemplate(true);
    else if (!mx && hasSplit && !st.id && !st.saved) adaptTemplate(false);
    if (fill && res.runs.length) {
      // A new analysis gets samples tables from the report; an existing one
      // merges the report's runs into the tables it has.
      for (const n of Object.values(st.config.nodes)) {
        if (n.step !== "samples" || (st.id && !n.params.samples)) continue;
        const old = Object.fromEntries((n.params.samples || []).map((x) => [x.run, x]));
        n.params.samples = res.runs.map((r) => old[r] || newSampleRow(r));
      }
    }
    refreshDraftState();
    drawAll();
  }
  // The default workflow for a multiplexed / label-free report, keeping the
  // settings of the first node of each step.
  function adaptTemplate(mx) {
    const first = {};
    for (const id of tree().order) { const n = st.config.nodes[id]; if (n.step !== "channel_split" && !(n.step in first)) first[n.step] = n; }
    const t = normTree(spec.templates[mx ? "multiplexed" : "labelfree"], CAT);
    for (const n of Object.values(t.nodes)) {
      const f = first[n.step];
      if (f) { Object.assign(n.params, clone(f.params)); n.skip = f.skip; }
    }
    t.ui = st.config.ui;
    t.ui.hidden = [];
    st.config = t;
    toast(mx ? "Multiplexed report: switched to the per-channel workflow" : "Label-free report: switched to the label-free workflow");
    st.sel = null;
  }

  // Rows of a node's table ([] until fetched; redraws when they arrive).
  function nodeRows(id, file, redraw) {
    const ss = statusOf(id);
    if (!st.id || !ss || !ss.record || !ss.dir) return [];
    const key = `${ss.dir}/${file}`;
    if (!(key in st.tables)) {
      st.tables[key] = [];
      fetchTable(`${st.out_dir}/${ss.dir}/${file}`, ss.record.finished)
        .then((rows) => { st.tables[key] = rows; if (current(rid) && redraw) redraw(); })
        .catch(() => {});
    }
    return st.tables[key];
  }

  function samplesEditor(id) {
    const params = st.config.nodes[id].params;
    const box = h("div", { style: "margin-top:12px" });
    // redraw: the table's shape changed (cleared, loaded, a column added or
    // removed). Redraw now rather than waiting for focus to leave the panel:
    // after a confirm()/prompt() focus returns to the last-edited cell, and
    // redrawParams would otherwise defer until that cell loses focus.
    const changed = (redraw) => {
      refreshDraftState(); drawHead(); drawFlow(); drawOutputHeader();
      if (redraw) afterPointer(() => {
        if (st.sel !== id) return;
        if (paramsCol.contains(document.activeElement)) document.activeElement.blur();
        drawParams();
      });
    };
    if (!params.samples) {
      box.append(h("div", { class: "callout info small" }, "No samples table: every run goes forward with one batch and no conditions (no differential abundance). ",
        h("button", { class: "small", disabled: !report().startsWith("/") || null, onclick: async () => {
          const res = await attempt(() => api("POST", "/api/pio/runs", runsBody()), "Runs");
          if (!res || !current(rid)) return;
          if (!res.runs.length) { toast("No report yet, and no processed runs to list", "warn"); return; }
          st.channels = res.channels;
          keepFolders(res);
          params.samples = res.runs.map(newSampleRow);
          changed(true);
        } }, "Load runs from the report")));
      return box;
    }
    const rows = params.samples;
    const withTime = isMx() && turnoverOn();
    const withFolder = nFolders() >= 2;
    const withSource = nSources() >= 2;
    const covs = [...new Set(rows.flatMap((x) => Object.keys(x.covariates || {})))].sort();
    const ids = Object.fromEntries(nodeRows(id, "runs.csv", () => st.drawSampleRows && st.drawSampleRows()).map((r) => [String(r.Run), r]));
    const sub = h("input", { type: "text", placeholder: "run-name substring", style: "width:170px" });
    const label = h("input", { type: "text", placeholder: "label", style: "width:130px" });
    const apply = (field) => {
      const k = sub.value.trim(), v = label.value.trim();
      if (!k || !v) { toast("Give a run-name substring and a label", "bad"); return; }
      let n = 0;
      for (const x of rows) if (x.run.includes(k)) { x[field] = v; n++; }
      toast(`${field} set on ${n} run(s)`);
      drawRows(); drawCounts(); changed();
    };
    const countsEl = h("div", { class: "muted small" });
    const drawCounts = () => {
      const c = {};
      for (const x of rows) if (x.include) c[x.condition || "unknown"] = (c[x.condition || "unknown"] || 0) + 1;
      const parts = Object.entries(c).map(([k, v]) => `${k}: ${v}`);
      const nOut = rows.filter((x) => !x.include).length;
      if (nOut) parts.push(`left out: ${nOut}`);
      countsEl.textContent = parts.join(" · ");
    };
    drawCounts();
    const cell = (x, field, w) => h("input", {
      type: "text", value: x[field] ?? "", style: `width:${w}`,
      oninput: (e) => {
        const t = e.target.value.trim();
        if (field === "time") x.time = t === "" ? null : t;
        else if (field === "subject") { if (t) x.subject = t; else delete x.subject; }
        else x[field] = e.target.value;
        drawCounts(); changed();
      },
    });
    const covCell = (x, c) => h("input", {
      type: "text", value: (x.covariates || {})[c] ?? "", style: "width:70px",
      oninput: (e) => { x.covariates = { ...(x.covariates || {}) }; const t = e.target.value.trim(); x.covariates[c] = t === "" ? null : t; changed(); },
    });
    const override = (run) => params.force_keep.includes(run) ? "keep" : params.force_drop.includes(run) ? "drop" : "";
    const setOverride = (run, v) => {
      params.force_keep = params.force_keep.filter((r) => r !== run);
      params.force_drop = params.force_drop.filter((r) => r !== run);
      if (v === "keep") params.force_keep.push(run);
      if (v === "drop") params.force_drop.push(run);
      changed();
    };
    const th = (t, title, extra) => h("td", { class: "muted small", title: title || null }, t, extra || null);
    const rowsBox = h("div", { style: "max-height:520px;overflow:auto;margin-top:8px" });
    const drawRows = () => put(rowsBox,
      h("table", { class: "files samples" },
        h("tr", {}, th("Use"), th("Run"), withFolder ? th("Folder", "The folder the run's raw file came from") : null,
          withSource ? th("Source", "The report(s) the run is in (Read report: further reports)") : null, th("Condition"), th("Batch"),
          th("Subject", "Paired / repeated-measures designs: block on subject in the differential-abundance step"),
          covs.map((c) => th(c, "Numeric covariate (a term of the DE fit)", h("button", { class: "link small", title: `Remove ${c}`, onclick: () => {
            for (const x of rows) if (x.covariates) { delete x.covariates[c]; if (!Object.keys(x.covariates).length) delete x.covariates; }
            changed(true);
          } }, " ×"))),
          withTime ? th("Pulse time") : null,
          th("Peptides", "Identified peptides (this step's last run)"), th("Proteins", "Identified protein groups"),
          th("Override", "Always keep or drop this run, whatever later filters say")),
        rows.map((x) => {
          const idr = ids[x.run] || {};
          const ex = excludedBy(x.run);
          return h("tr", {},
            h("td", {}, h("input", { type: "checkbox", checked: x.include, onchange: (e) => { x.include = e.target.checked; drawCounts(); changed(); } })),
            h("td", { class: "fname" }, x.run,
              ex ? h("div", { class: "small", style: "color:var(--warn);font-family:inherit" }, `Excluded by name ("${ex}", Read report)`) : null,
              idr.duplicate_of ? h("div", { class: "small", style: "color:var(--warn);font-family:inherit" }, `Same content as ${idr.duplicate_of}`) : null),
            withFolder ? h("td", { class: "muted small", title: st.folderPaths[x.run] || null }, st.folders[x.run] || "—") : null,
            withSource ? h("td", { class: "muted small" }, (st.sources[x.run] || "—").replace(/,/g, ", ")) : null,
            h("td", {}, cell(x, "condition", "120px")),
            h("td", {}, cell(x, "batch", "80px")),
            h("td", {}, cell(x, "subject", "80px")),
            covs.map((c) => h("td", {}, covCell(x, c))),
            withTime ? h("td", {}, cell(x, "time", "60px")) : null,
            h("td", { class: "small" }, idr.n_peptides ?? "—"),
            h("td", { class: "small" }, idr.n_protein_groups ?? "—"),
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
        h("button", { class: "small", onclick: () => apply("subject") }, "Set subject"),
        h("button", { class: "small", disabled: !withFolder || null,
          title: withFolder ? "Set each run's batch to the folder its raw file came from" : "The runs' raw files are all in one folder (or their folders are not known)",
          onclick: () => {
            let n = 0;
            for (const x of rows) if (st.folders[x.run]) { x.batch = st.folders[x.run]; n++; }
            toast(`batch set from the raw folder on ${n} run(s)`);
            drawRows(); changed();
          } }, "Batch by raw folder"),
        withSource ? ["batch", "condition"].map((field) => h("button", { class: "small",
          title: `Set each run's ${field} to the label of the report it is in (runs in several reports: their labels joined by +)`,
          onclick: () => {
            let n = 0;
            for (const x of rows) if (st.sources[x.run]) { x[field] = st.sources[x.run].split(",").join("+"); n++; }
            toast(`${field} set from the source report on ${n} run(s)`);
            drawRows(); drawCounts(); changed();
          } }, `${field === "batch" ? "Batch" : "Condition"} by source`)) : null),
      h("div", { class: "row small", style: "margin-bottom:10px" },
        h("button", { class: "small", onclick: () => {
          const name = (prompt("Covariate name (a numeric value per run, e.g. a cell-cycle score):") || "").trim();
          if (!name) return;
          if (covs.includes(name)) { toast("That covariate is already there", "bad"); return; }
          for (const x of rows) x.covariates = { ...(x.covariates || {}), [name]: null };
          changed(true);
        } }, "+ Covariate column"),
        h("button", { class: "small", onclick: () => loadRuns(true), title: "Add runs from the report that are not in the table" }, "Reload runs"),
        h("button", { class: "small link", onclick: () => { if (confirm("Drop the samples table? Every run then goes forward with one batch and no conditions.")) { params.samples = null; changed(true); } } }, "Clear table")),
      countsEl,
      rowsBox,
      h("div", { class: "help muted small", style: "margin-top:8px" },
        "Unticked runs are left out. A batch label shared by every run adds no batch term; differential abundance needs two conditions. ",
        "Covariates must have a value for every run they are used for."));
    return box;
  }

  // -- RNA samples (the RNA table step) ------------------------------------------------------
  // The protein run an RNA sample name points at: the same name, else the one
  // run containing it (or contained in it).
  const guessRun = (sample, runs) => {
    if (runs.includes(sample)) return sample;
    const s = sample.toLowerCase();
    const hits = runs.filter((r) => r.toLowerCase().includes(s) || s.includes(r.toLowerCase()));
    return hits.length === 1 ? hits[0] : "";
  };

  function rnaSamplesEditor(id) {
    const params = st.config.nodes[id].params;
    const box = h("div", { style: "margin-top:12px" });
    const sid = nearestSamples(id);
    const runs = ((sid && st.config.nodes[sid].params.samples) || []).filter((x) => x.include).map((x) => x.run);
    const pconds = conditionsAt(id);
    const changed = (redraw) => {
      refreshDraftState(); drawHead(); drawFlow(); drawOutputHeader();
      if (redraw) afterPointer(() => {
        if (st.sel !== id) return;
        if (paramsCol.contains(document.activeElement)) document.activeElement.blur();
        drawParams();
      });
    };
    const load = async (merge) => {
      const path = (params.rna_path || "").trim();
      if (!path.startsWith("/")) { toast("Give the absolute path of the RNA table first", "bad"); return; }
      const res = await attempt(() => api("POST", "/api/pio/rna_columns", { path }), "RNA table");
      if (!res || !current(rid)) return;
      const old = Object.fromEntries((params.rna_samples || []).map((x) => [x.sample, x]));
      params.rna_samples = res.samples.map((c) => (merge && old[c]) || { sample: c, include: true, condition: "", run: guessRun(c, runs) });
      const other = res.other_columns.length ? ` Not samples: ${res.other_columns.join(", ")}.` : "";
      toast(`${res.samples.length} sample column(s).${other}`);
      changed(true);
    };
    if (!params.rna_samples) {
      box.append(h("div", { class: "callout info small" },
        "No RNA samples table: every numeric column is a sample, matched to a protein run of the same name, with no conditions (no RNA differential expression or condition comparisons). ",
        h("button", { class: "small", disabled: !(params.rna_path || "").startsWith("/") || null, onclick: () => load(false) }, "Load samples from the table")));
      return box;
    }
    const rows = params.rna_samples;
    const sub = h("input", { type: "text", placeholder: "sample-name substring", style: "width:170px" });
    const label = h("input", { type: "text", placeholder: "condition", style: "width:130px", list: `rna-conds-${id}` });
    const countsEl = h("div", { class: "muted small" });
    const drawCounts = () => {
      const c = {};
      for (const x of rows) if (x.include && x.condition) c[x.condition] = (c[x.condition] || 0) + 1;
      const inc = rows.filter((x) => x.include);
      const shared = Object.keys(c).filter((k) => pconds.includes(k));
      const parts = Object.entries(c).map(([k, v]) => `${k}: ${v}${pconds.includes(k) ? "" : " (not a protein condition)"}`);
      parts.push(`no condition: ${inc.filter((x) => !x.condition).length}`);
      parts.push(`matched to a run: ${inc.filter((x) => x.run).length}`);
      parts.push(`left out: ${rows.length - inc.length}`);
      countsEl.textContent = `${parts.join(" · ")} — ${shared.length} condition${shared.length === 1 ? "" : "s"} shared with the proteins`;
    };
    drawCounts();
    const rowsBox = h("div", { style: "max-height:520px;overflow:auto;margin-top:8px" });
    const apply = () => {
      const k = sub.value.trim(), v = label.value.trim();
      if (!k) { toast("Give a sample-name substring", "bad"); return; }
      let n = 0;
      for (const x of rows) if (x.sample.includes(k)) { x.condition = v; n++; }
      toast(`condition set on ${n} sample(s)`);
      drawRows(); drawCounts(); changed();
    };
    const runSelect = (x) => {
      const opts = ["", ...runs];
      if (x.run && !opts.includes(x.run)) opts.push(x.run);
      const sel = h("select", { class: "small", style: "max-width:260px", onchange: (e) => { x.run = e.target.value; drawCounts(); changed(); } },
        opts.map((r) => h("option", { value: r }, !r ? "—" : runs.includes(r) ? r : `${r} (not an included run)`)));
      sel.value = x.run || "";
      return sel;
    };
    const th = (t, title) => h("td", { class: "muted small", title: title || null }, t);
    const drawRows = () => put(rowsBox,
      h("table", { class: "files samples" },
        h("tr", {}, th("Use"), th("RNA sample"),
          th("Condition", "RNA differential expression; compared with the protein condition of the same name"),
          th("Protein run", "The protein sample measured from the same material (sample-level comparisons)")),
        rows.map((x) => h("tr", {},
          h("td", {}, h("input", { type: "checkbox", checked: x.include, onchange: (e) => { x.include = e.target.checked; drawCounts(); changed(); } })),
          h("td", { class: "fname" }, x.sample),
          h("td", {}, h("input", { type: "text", value: x.condition, style: "width:120px", list: `rna-conds-${id}`,
            oninput: (e) => { x.condition = e.target.value.trim(); drawCounts(); changed(); } })),
          h("td", {}, runSelect(x))))));
    drawRows();
    put(box,
      h("datalist", { id: `rna-conds-${id}` }, pconds.map((c) => h("option", { value: c }))),
      h("div", { class: "row small", style: "margin-bottom:10px" },
        "Samples containing", sub, "→", label,
        h("button", { class: "small", onclick: apply }, "Set condition")),
      h("div", { class: "row small", style: "margin-bottom:10px" },
        h("button", { class: "small", disabled: !runs.length || null,
          title: runs.length ? "Match each sample to the protein run of the same name (or the one run containing it)" : "No samples table above",
          onclick: () => {
            let n = 0;
            for (const x of rows) { const r = guessRun(x.sample, runs); if (r) { x.run = r; n++; } }
            toast(`${n} of ${rows.length} sample(s) matched by name`);
            drawRows(); drawCounts(); changed();
          } }, "Match runs by name"),
        h("button", { class: "small", onclick: () => { for (const x of rows) x.run = ""; drawRows(); drawCounts(); changed(); } }, "Clear matches"),
        h("button", { class: "small", onclick: () => load(true), title: "Re-read the table's columns, keeping what is set" }, "Reload columns"),
        h("button", { class: "small link", onclick: () => { if (confirm("Drop the RNA samples table?")) { params.rna_samples = null; changed(true); } } }, "Clear table")),
      countsEl,
      rowsBox,
      h("div", { class: "help muted small", style: "margin-top:8px" },
        "Two kinds of comparison, either or both. ",
        h("b", {}, "Conditions"), ": name RNA conditions as the protein ones",
        pconds.length ? ` (${pconds.join(", ")})` : "",
        " to compare condition fold changes, DE genes and enriched terms. ",
        h("b", {}, "Samples"), ": pick the protein run measured from the same material, for per-sample comparisons (at least 3). ",
        "Unticked samples are left out."));
    return box;
  }

  function redrawParams() {
    // Wait only while text is being typed: a select or checkbox has already
    // committed its value, and deferring would hide fields that depend on it
    // (e.g. the reference condition after choosing "Each vs a reference").
    const a = document.activeElement;
    const typing = a && (a.tagName === "TEXTAREA" || (a.tagName === "INPUT" && !/^(checkbox|radio|button|submit)$/.test(a.type)));
    if (paramsCol.contains(a) && typing) {
      paramsCol.addEventListener("focusout", () => setTimeout(() => {
        if (!paramsCol.contains(document.activeElement)) drawParams();
      }, 0), { once: true });
      return;
    }
    drawParams();
  }

  function drawParams() {
    const id = st.sel;
    if (!id || !st.config.nodes[id]) { put(paramsBox); return; }
    const n = tree().T[id], s = CAT[n.step] || { title: n.step, fields: [], desc: "" };
    const state = nodeState(id);
    const isRoot = id === rootId();
    const canRun = !blocked() && n.active && !n.missing.length;
    const orgdb = ["enrich", "annotate"].includes(n.step) && st.orgdbs && n.params.go_organism !== "auto" && !st.orgdbs.includes(n.params.go_organism);
    // The samples table needs room: the parameters column widens for it.
    grid.classList.toggle("wide-params", n.step === "samples" || n.step === "rna_load");
    put(paramsBox,
      h("div", { class: "ws-col-head" }, h("span", {}, "Parameters"),
        h("span", { class: "muted small" }, "Scroll past the ends to move along the branch")),
      h("div", { class: "row between", style: "margin-bottom:4px" },
        h("div", { class: "row" }, h("h2", { style: "margin:0" }, s.title), nodeBadge(state)),
        h("span", { class: "muted small mono", title: "Node id" }, id)),
      n.label ? h("div", { class: "small", style: "margin-bottom:4px" }, h("b", {}, "Branch: "), n.label) : null,
      picksBlock(id),
      s.desc ? h("div", { class: "muted small", style: "margin-bottom:10px" }, s.desc) : null,
      n.missing.length ? h("div", { class: "callout bad small" }, `Needs ${n.missing.map((x) => artTitle(CAT, x)).join(", ")} above it in this branch.`) : null,
      n.na ? h("div", { class: "callout info small" }, "Applies to multiplexed (SILAC / plexDIA) reports only; this report is label-free.") : null,
      n.skip ? h("div", { class: "callout info small" }, s.skip === "off" ? "Skipped: its results are left out." : "Skipped: the data passes through unchanged.",
        " ", h("button", { class: "small", onclick: () => { st.config.nodes[id].skip = false; structureChanged(); } }, "Turn on")) : null,
      isRoot ? setupBlock(id) : null,
      fieldsBlock(id, isRoot ? ["report"] : []),
      n.step === "samples" ? samplesEditor(id) : null,
      n.step === "rna_load" ? rnaSamplesEditor(id) : null,
      n.step === "channel_split" && n.params.stream === "channels" && !tree().T[n.parent].children.some((c) => st.config.nodes[c].step === "channel_split" && st.config.nodes[c].params.stream === "total")
        ? h("div", { class: "callout info small", style: "margin-top:10px" }, "Also analyse total protein (channels added together)? ",
          h("button", { class: "small", onclick: () => {
            const c = forkNode(id, true, { stream: "total", sum_channels: st.channels.filter((x) => x !== "L") });
            st.config.nodes[c].label = "Total protein";
            if (!n.label) st.config.nodes[id].label = "Per channel";
            recompute();
            for (const x of subtree(c)) if (CAT[st.config.nodes[x].step].stream) delete st.config.nodes[x];
            st.config.order = st.config.order.filter((x) => x in st.config.nodes);
            structureChanged(c);
          } }, "Add a total-protein branch")) : null,
      orgdb ? h("div", { class: "callout warn small", style: "margin-top:10px" }, `The ${n.params.go_organism} annotation package (org.*.eg.db) is not installed in the env.`) : null,
      h("div", { class: "row ws-actions" },
        h("button", { class: "small primary", disabled: !canRun || null, onclick: (e) => submit({ nodes: [id] }, e.target),
          title: "Run this step (with its plots), and anything it reads that is not current" }, n.kind === "plot" ? "Draw this plot" : "Run this step"),
        n.kind !== "plot" ? h("button", { class: "small", disabled: !canRun || null, onclick: (e) => submit({ through: id }, e.target),
          title: "Run what is not current, up to and including this step" }, "Run up to here") : null,
        !isRoot && n.kind !== "plot" ? h("button", { class: "small", title: "Copy this step and those below it as a new branch", onclick: () => { const c = forkNode(id, true); structureChanged(c); focusNode(c); } }, "Fork") : null,
        h("button", { class: "small", title: "More actions", onclick: (e) => { const r = e.target.getBoundingClientRect(); (n.kind === "plot" ? plotMenu : nodeMenu)(id, r.left, r.bottom + 4); } }, "More ▾")),
      st.edited.has(id) && statusOf(id) && statusOf(id).record ? h("div", { class: "muted small", style: "margin-top:6px" },
        "Edited since its outputs were made. To keep those and try the new settings beside them, ",
        h("button", { class: "link small", onclick: () => forkInstead(id) }, "fork instead"), ".") : null);
  }

  // Undo the edits to a node and put them on a copy of it instead.
  function forkInstead(id) {
    const sv = savedCfg();
    if (!sv || !sv.nodes[id]) return;
    const draft = clone(st.config.nodes[id]);
    st.config.nodes[id] = clone(sv.nodes[id]);
    refreshDraftState();
    const c = forkNode(id, true, draft.params);
    st.config.nodes[c].skip = draft.skip;
    structureChanged(c);
    focusNode(c);
  }

  // -- output panel ---------------------------------------------------------------------
  const outHead = h("div");
  const outMain = h("div");
  // The selection bar sits below the output, pinned to the bottom of the
  // column: appearing there moves nothing that is being clicked.
  put(outBox, outHead, outMain, pickBar());

  function drawOutputHeader() {
    const id = st.sel;
    if (!id || !st.config.nodes[id]) { put(outHead); return; }
    const state = nodeState(id), ss = statusOf(id);
    const rec = ss && ss.record;
    put(outHead,
      h("div", { class: "ws-col-head" }, h("span", {}, "Output"),
        rec ? h("span", { class: "muted small" }, `finished ${fmtAgo(rec.finished)} in ${Math.round(rec.seconds)} s`) : null),
      ["edited", "affected"].includes(state) && rec ? h("div", { class: "callout warn small" },
        state === "edited" ? "These results were made with the saved settings; run the step to apply your edits."
          : "A step this one reads was edited; these results will be recomputed.") : null,
      state === "stale" && ss ? h("div", { class: "callout warn small" }, "From an earlier run: ",
        [(ss.changed || []).length ? `settings changed (${ss.changed.join(", ")})` : "",
          (ss.upstream || []).length ? `inputs changed (${ss.upstream.map((x) => artTitle(CAT, x)).join(", ")})` : ""].filter(Boolean).join("; ") || "made from other inputs") : null);
  }

  const outSigOf = (id) => {
    const ss = statusOf(id) || {};
    return stable([id, st.compare, ss.state, ss.dir, ss.record && ss.record.finished, ss.attempt && ss.attempt.state, active()]);
  };

  function drawOutput(force) {
    const id = st.sel;
    if (!id) { put(outMain); return; }
    const sig = outSigOf(id);
    drawOutputHeader();
    if (!force && sig === st.outSig) return;
    st.outSig = sig;
    if (st.compare) {
      put(outMain, h("div", { class: "compare" },
        [id, st.compare].map((x) => h("div", { class: "compare-col" },
          h("div", { class: "row", style: "margin-bottom:6px" }, h("b", {}, st.config.nodes[x].label || x), nodeBadge(nodeState(x))),
          h("div", { class: "fc-chips", style: "margin-bottom:6px" }, diffChips(x).map((c) => h("span", { class: "fc-chip" }, c))),
          resultsOf(x, true)))),
      h("button", { class: "small", style: "margin-top:10px", onclick: () => { st.compare = null; drawOutput(true); } }, "Close comparison"));
      return;
    }
    const state = nodeState(id), ss = statusOf(id) || {};
    const n = tree().T[id];
    const att = ss.attempt || {};
    const parts = [];
    if (state === "running" || (att.state === "running" && active())) {
      parts.push(h("div", { class: "callout info small" }, h("span", { class: "spinner" }), " Running",
        att.started ? ` since ${fmtAgo(att.started)}` : "",
        ss.running_old ? " with the settings the job started with; it will be stale when it finishes (run it again to use the new ones)" : ""), nodeLogEl(id, true));
    } else if (["failed", "interrupted", "blocked", "invalid"].includes(state) && !(state === "invalid" && n.missing.length)) {
      parts.push(h("div", { class: "callout bad small" },
        h("b", {}, state === "interrupted" ? "The job ended while this step ran. " : state === "blocked" ? "Not run: " : "This step failed: "),
        att.error || ss.error || ""),
      att.traceback ? h("details", {}, h("summary", { class: "small", style: "cursor:pointer" }, "Traceback"),
        h("pre", { class: "log", style: "height:auto;max-height:300px" }, att.traceback)) : null,
      state !== "blocked" ? nodeLogEl(id, false) : null);
    }
    if (ss.record) parts.push(resultsOf(id, false));
    else if (!["running", "failed", "interrupted", "blocked"].includes(state)) {
      parts.push(h("div", { class: "empty small" },
        state === "skipped" ? (CAT[n.step].skip === "off" ? "Skipped: its results are left out." : "Skipped: the data passes through unchanged.")
          : state === "n/a" ? "Not applicable to this report."
          : state === "invalid" ? "This step can't run here (see its parameters)."
          : !st.id ? "Save or run the analysis to see results here."
          : h("div", {}, "Not run yet. ", h("button", { class: "small primary", disabled: blocked() || !n.active || null, onclick: (e) => submit({ nodes: [id] }, e.target) }, n.kind === "plot" ? "Draw it" : "Run this step"))));
    }
    if (["quant", "correct"].includes(n.step) && ss.record) parts.push(proteinLookup(id));
    put(outMain, parts);
    if (st.focusPlot) {
      const fig = outMain.querySelector(`[data-file="${CSS.escape(st.focusPlot)}"]`);
      st.focusPlot = null;
      if (fig) { fig.scrollIntoView({ block: "center" }); fig.classList.add("flash"); setTimeout(() => fig.classList.remove("flash"), 1200); }
    }
  }

  function nodeLogEl(id, follow) {
    const pre = h("pre", { class: "log", style: "height:280px" }, "Loading the log…");
    const load = async () => {
      if (!st.id || !pre.isConnected) return;
      const r = await attempt(() => api("GET", `/api/pio/${st.id}/nodelog?${new URLSearchParams({ node: id })}`));
      if (!r || !pre.isConnected) return;
      const atBottom = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 40;
      pre.textContent = r.text || "No log lines for this step yet.";
      if (atBottom || follow) pre.scrollTop = pre.scrollHeight;
    };
    setTimeout(load, 0);
    if (follow) st.nodeLogPoll = load;
    return h("div", { style: "margin-top:8px" }, h("div", { class: "small muted", style: "margin-bottom:4px" }, "Log of this step"), pre);
  }

  function summaryBlock(sum) {
    if (!sum || !Object.keys(sum).length) return null;
    const fmt = (v) => {
      if (v === null || v === undefined || v === "") return "—";
      if (Array.isArray(v)) return v.length ? v.map((x) => (typeof x === "object" ? Object.entries(x).filter(([, y]) => y !== null && y !== "").map(([k, y]) => `${k} ${fmtCell(y)}`).join(", ") : x)).join("; ") : "none";
      if (typeof v === "object") return Object.keys(v).length ? Object.entries(v).map(([k, y]) => `${k}: ${typeof y === "object" && y !== null ? fmt(y) : fmtCell(y)}`).join(" · ") : "none";
      return fmtCell(v);
    };
    return h("dl", { class: "detail-grid", style: "margin:8px 0 12px" },
      Object.entries(sum).filter(([k]) => k !== "skipped_plots").map(([k, v]) =>
        h("div", {}, h("dt", {}, k.replace(/_/g, " ")), h("dd", { class: "small" }, fmt(v)))));
  }

  // An "i" button and the note it shows or hides: what a plot's axes or a
  // table's columns mean. [null, null] without a note.
  function infoToggle(text) {
    if (!text) return [null, null];
    const box = h("div", { class: "info-box small", hidden: true }, text);
    const btn = h("button", { type: "button", class: "info-btn", title: "What this shows", "aria-label": "What this shows", "aria-expanded": "false",
      onclick: (e) => { e.stopPropagation(); box.hidden = !box.hidden; btn.setAttribute("aria-expanded", String(!box.hidden)); } }, "i");
    return [btn, box];
  }

  function resultsOf(id, compact) {
    const ss = statusOf(id);
    const rec = ss && ss.record;
    if (!rec) return h("div", { class: "muted small" }, "No results.");
    const dir = nodeDir(ss), v = rec.finished;
    const m = rec.manifest || { plots: [], tables: [] };
    const isPlot = tree().T[id] && tree().T[id].kind === "plot";
    const items = m.plots.map((x) => ({ url: fileUrl(`${dir}/${x.file}`, v), title: x.title, caption: x.caption, info: x.info, file: x.file,
      hits: x.hits ? fileUrl(`${dir}/${x.hits}`, v) : null, node: id }));
    const big = (i) => lightbox(items, i, lightboxCtl());
    const tableOpts = (x) => ({ ...(x.item ? { item: x.item, pick: st.pick, from: { node: id, what: `table ${x.title || x.file}` }, bar: pickBar } : {}),
      onProtein: (r, col) => proteinPanel(r, col, id) });
    const skipped = (rec.summary || {}).skipped_plots || [];
    return h("div", { style: nodeState(id) === "current" ? "" : "opacity:.85" },
      summaryBlock(rec.summary),
      skipped.length ? h("div", { class: "callout warn small" }, `Not drawn: ${skipped.map((x) => `${x.title || x} (${x.reason || "failed"})`).join("; ")}`) : null,
      items.length ? (isPlot && !compact
        ? h("div", { class: "plot-large" }, items.map((it, i) => {
          const [btn, box] = infoToggle(it.info);
          const img = h("img", { src: it.url, alt: it.title, loading: "lazy", onclick: () => big(i) });
          return h("figure", { "data-file": it.file },
            it.hits ? hitFigure(img, it.hits, plotCtl(it, () => big(i))) : img,
            h("figcaption", { class: "small" }, it.title, it.caption ? h("span", { class: "muted" }, ` — ${it.caption}`) : null, btn,
              it.hits ? h("button", { type: "button", class: "info-btn", title: "Enlarge", "aria-label": "Enlarge", onclick: () => big(i) }, "⤢") : null), box);
        }))
        : h("div", { class: "gallery" }, items.map((it, i) => {
          const [btn, box] = infoToggle(it.info);
          return h("figure", { title: it.caption || null, "data-file": it.file },
            h("img", { src: it.url, loading: "lazy", alt: it.title, onclick: () => big(i) }),
            h("figcaption", { class: "small" }, it.title, btn), box);
        }))) : null,
      m.tables.length && compact ? h("div", { class: "stack small", style: "margin-top:10px" }, m.tables.map((x) => h("div", { class: "row between" },
        h("span", { class: "ellipsis grow", title: [x.caption || x.title, x.info].filter(Boolean).join("\n\n") }, x.title),
        h("button", { class: "small", onclick: () => showTable(x.title, `${dir}/${x.file}`, v, dl && dl.start, tableOpts(x)) }, "View")))) : null,
      m.tables.length && !compact ? h("table", { class: "files", style: "margin-top:10px" }, m.tables.map((x) => {
        const [btn, box] = infoToggle(x.info);
        return h("tr", {},
        h("td", {}, x.title, btn, x.caption ? h("div", { class: "muted small" }, x.caption) : null, box),
        h("td", { class: "size" }, x.rows != null ? `${x.rows} rows` : ""),
        h("td", { class: "act" },
          h("button", { class: "small", onclick: () => showTable(x.title, `${dir}/${x.file}`, v, dl && dl.start, tableOpts(x)) }, "View"), " ",
          dl ? h("button", { class: "small", onclick: () => dl.start(`${dir}/${x.file}`) }, "Download") : null));
      })) : null,
      !compact && dl ? h("div", { style: "margin-top:10px" }, h("button", { class: "small", onclick: () => dl.start(dir) }, "Download this step's folder")) : null);
  }

  // -- selections: runs and protein groups picked in plots and tables ---------------------
  const plotCtl = (it, onEnlarge) => ({ pick: st.pick, from: { node: it.node, what: `plot ${it.title || it.file}` }, onAxis: (a) => openAxisTable(it.node, a), onEnlarge });
  const lightboxCtl = () => ({ figure: (it, img) => hitFigure(img, it.hits, plotCtl(it, null)), bar: pickBar });

  // A plot axis's table (PCA loadings), sorted by that axis.
  function openAxisTable(id, axis) {
    const ss = statusOf(id), rec = ss && ss.record;
    if (!rec) return;
    const meta = ((rec.manifest || {}).tables || []).find((t) => t.file === axis.table) || { title: axis.table };
    showTable(`${meta.title}: ${axis.title}`, `${nodeDir(ss)}/${axis.table}`, rec.finished, dl && dl.start,
      { ...(meta.item ? { item: meta.item, pick: st.pick, from: { node: id, what: `table ${meta.title}, by ${axis.title}` }, bar: pickBar } : {}), sortAbs: axis.column,
        onProtein: (r, col) => proteinPanel(r, col, id) });
  }

  const pickFrom = () => {
    const f = st.pick.from && st.pick.from in st.config.nodes ? st.pick.from : st.sel;
    return f && tree().T[f] ? dataOf(f) : null;
  };
  const proteinStage = () => (CAT.protein_select ? st.pickStage : "after");
  const featureCutFields = () => ((CAT.feature_cut || {}).fields || []).some((f) => f.key === "drop_proteins");

  // The selection bar: what is selected and what to do with it. One per place
  // it is shown (output panel, enlarged plot, table); each follows the selection.
  function pickBar() {
    const box = h("div", { class: "pick-bar", hidden: true, role: "region", "aria-label": "Selection" });
    const draw = () => {
      const kinds = ["run", "protein"].filter((k) => st.pick.count(k));
      box.hidden = !kinds.length;
      if (!kinds.length) { put(box); return; }
      const where = h("select", { class: "small", style: "width:auto", title: "Change the step in place, or try it on a copy (a new branch) and keep the current results",
        onchange: (e) => { st.pickWhere = e.target.value; } },
        h("option", { value: "branch" }, "in this branch"), h("option", { value: "fork" }, "in a new branch"));
      where.value = st.pickWhere;
      put(box, kinds.flatMap((k) => [pickRow(k), st.pickShow[k] ? pickDetails(k) : null]), h("div", { class: "pick-row small" }, h("span", {}, "Apply"), where,
        h("span", { class: "muted ellipsis" }, "· then run the step it changes (selected for you)")));
    };
    const off = st.pick.on(() => { if (!box.isConnected) { if (box._seen) off(); return; } box._seen = true; draw(); });
    draw();
    return box;
  }
  function pickRow(k) {
    const items = [...st.pick.sel[k].entries()];
    const names = items.slice(0, 4).map(([id, l]) => (l && l !== id ? l : id)).join(", ") + (items.length > 4 ? ` and ${items.length - 4} more` : "");
    const from = pickFrom();
    const before = k === "protein" && proteinStage() === "before";
    const target = !from ? null : k === "run" ? nearestSamples(from) : before || featureCutFields() ? true : null;
    const why = !from ? "" : k === "run" ? (target ? "" : "No Samples step above this plot.")
      : (target ? "" : "The cluster's proteomeio has no manual feature cuts; update it.");
    const act = (mode) => (e) => (k === "run" ? applyRuns(mode, e) : applyProteins(mode, e));
    const note = k === "run"
      ? `Samples step: ${isMx() ? "ticks whole MS runs (every channel)" : "ticks the runs"}`
      : before ? "Manual protein removal step (after contaminant removal): taken out of the data, so out of quantification and the DE fit too"
        : "Feature cut step: later steps show and test only the proteins kept (quantification and the DE fit use every protein)";
    const stageSel = k === "protein" && CAT.protein_select ? (() => {
      const sel = h("select", { class: "small", style: "width:auto",
        title: "Before: remove them from the data (contaminants, proteins that should not be there). After: keep them in the fit and hide them from the results (real but not of interest).",
        onchange: (e) => { st.pickStage = e.target.value; st.pick.refresh(); } },
        h("option", { value: "after" }, "after quantification / DE fit"),
        h("option", { value: "before" }, "before quantification / DE fit"));
      sel.value = proteinStage();
      return sel;
    })() : null;
    return h("div", { class: "pick-row" },
      h("b", {}, `${items.length} ${kindName(k, items.length)}`), h("span", { class: "ellipsis grow", title: items.map(([id]) => id).join("\n") }, names),
      stageSel,
      h("button", { class: "small", disabled: !target || null, title: why || `${note}: leave these out`, onclick: act("exclude") }, "Exclude"),
      h("button", { class: "small", disabled: !target || null, title: why || `${note}: keep only these`, onclick: act("alone") }, "Analyse alone"),
      k === "protein" && CAT.protein_sets ? h("button", { class: "small", disabled: !from || null,
        title: "Name these protein groups as a set in the Protein sets step (added above if there is none), to keep or drop them, or compare them, by name",
        onclick: () => saveAsSet() }, "Save as set…") : null,
      k === "protein" && ["annotate", "string_network"].some(scoped) ? h("button", { class: "small", disabled: !from || null,
        title: "Compartments, complexes or STRING interactions of these protein groups (a new step with its plots, beside the steps below)",
        onclick: (e) => { const r = e.currentTarget.getBoundingClientRect(); contextMenu(r.left, r.bottom, [
          scoped("annotate") ? { label: "Compartments & complexes", title: "Localization & complexes step: compartments and complexes over-represented among them, against all detected proteins", onclick: () => lookUpProteins("annotate") } : null,
          scoped("string_network") ? { label: "STRING network", title: "STRING network step: interactions among them (sends their accessions to string-db.org)", onclick: () => lookUpProteins("string_network") } : null,
        ].filter(Boolean)); } }, "Look up…") : null,
      h("button", { class: "small link", title: "Copy the ids, one per line", onclick: () => {
        navigator.clipboard.writeText(items.map(([id]) => id).join("\n")).then(() => toast(`Copied ${items.length} id${items.length === 1 ? "" : "s"}`), () => toast("Could not copy", "bad"));
      } }, "Copy"),
      h("button", { class: "small link", title: `Show or hide the table rows of these ${kindName(k, 2)}`,
        onclick: () => { st.pickShow[k] = !st.pickShow[k]; st.pick.refresh(); } }, st.pickShow[k] ? "Hide details" : "Details"),
      h("button", { class: "small link", onclick: () => st.pick.clear(k) }, "Clear"));
  }

  // The tables of runs / protein groups (kind k) at the step the selection was
  // picked from and the steps above it, nearest first: [{node, t, path, v}].
  function itemTables(k) {
    const start = st.pick.from && tree().T[st.pick.from] ? st.pick.from : st.sel;
    const out = [];
    for (let a = start; a && tree().T[a]; a = tree().T[a].parent) {
      const ss = statusOf(a), rec = ss && ss.record;
      if (!rec || !["current", "stale"].includes(ss.state)) continue;
      for (const t of (rec.manifest || {}).tables || [])
        if (t.item && t.item.kind === k) out.push({ node: a, t, path: `${nodeDir(ss)}/${t.file}`, v: rec.finished });
    }
    return out;
  }
  const detailRows = new Map();
  const rowsOf = (x) => {
    const key = `${x.path}@${x.v}`;
    if (!detailRows.has(key)) {
      if (detailRows.size > 30) detailRows.delete(detailRows.keys().next().value);
      detailRows.set(key, fetchTable(x.path, x.v));
    }
    return detailRows.get(key);
  };
  const stepTitle = (id) => (CAT[st.config.nodes[id].step] || {}).title || st.config.nodes[id].step;

  // The selected runs / protein groups as rows of one of those tables (the
  // nearest runs table for runs); runs get the Read step's run overview
  // columns too, protein groups the analysis's enriched terms and compartments.
  function pickDetails(k) {
    const box = h("div", { class: "pick-details small" });
    const tabs = itemTables(k);
    if (!tabs.length) {
      put(box, h("span", { class: "muted" }, k === "run" ? "No runs table at this step or above yet: run the Read step."
        : "No table of protein groups at this step or above yet: run a step that makes one (Protein sets, Quantify, DE fit)."));
      return box;
    }
    const keyOf = (x) => `${x.node}|${x.t.file}`;
    let cur = tabs.find((x) => keyOf(x) === st.pickTable[k])
      || (k === "run" ? tabs.find((x) => x.t.file === "runs.csv") : null) || tabs[0];
    const chooser = h("select", { class: "small", style: "width:auto; max-width:100%", title: "The table the rows come from",
      onchange: (e) => { st.pickTable[k] = e.target.value; st.pick.refresh(); } },
      tabs.map((x) => h("option", { value: keyOf(x) }, `${x.t.title} · ${stepTitle(x.node)}${x.node === tabs[0].node ? "" : ` (${x.node})`}`)));
    chooser.value = keyOf(cur);
    const body = h("div", { class: "muted" }, h("span", { class: "spinner" }), " Reading…");
    put(box, h("div", { class: "row small", style: "margin:4px 0" }, h("span", { class: "muted" }, "Rows from"), chooser), body);
    const ids = [...st.pick.sel[k].keys()];
    (async () => {
      const rows = await rowsOf(cur);
      const col = cur.t.item.column in (rows[0] || {}) ? cur.t.item.column : Object.keys(rows[0] || {})[0];
      const want = new Set(ids);
      const mine = rows.filter((r) => want.has(String(r[col]))).map((r) => ({ ...r }));
      const found = new Set(mine.map((r) => String(r[col])));
      const missing = ids.filter((x) => !found.has(x));
      let cols = Object.keys(rows[0] || {}).map((c) => ({ key: c, label: c, fmt: (r) => fmtCell(r[c]) ?? "—" }));
      // Runs: the Read step's overview of each run, for columns this table lacks.
      if (k === "run") {
        const read = tabs.filter((x) => x.t.file === "runs.csv" && x !== cur).pop();
        if (read) {
          const over = new Map((await rowsOf(read).catch(() => [])).map((r) => [String(r[read.t.item.column] ?? r.Run), r]));
          const extra = Object.keys(over.values().next().value || {}).filter((c) => c !== read.t.item.column && !cols.some((x) => x.key === c));
          for (const r of mine) { const o = over.get(String(r[col])); if (o) for (const c of extra) r[c] = o[c]; }
          cols = cols.concat(extra.map((c) => ({ key: c, label: c, title: "From the Read step's runs table", fmt: (r) => fmtCell(r[c]) ?? "—" })));
        }
      }
      if (k === "protein") {
        cols = cols.map((c) => (c.key !== col ? c : { ...c, fmt: (r) => accessionLinks(r[col]) }));
        const [terms, annot] = await Promise.all([enrichedTerms().catch(() => []), annotations().catch(() => null)]);
        const keysOf = (r) => new Set([...String(r.Genes ?? r.Gene ?? r.gene ?? "").split(";"),
          ...accessionsOf(r[col]).flatMap(([, a]) => (a ? [a, a.replace(/-\d+$/, "")] : []))].map((x) => x.trim().toLowerCase()).filter(Boolean));
        for (const r of mine) {
          const kk = keysOf(r), best = new Map();
          for (const t of terms) if ([...kk].some((x) => t.genes.has(x))) {
            const id = t.id || t.name, b = best.get(id);
            if (!b || (t.p ?? 1) < (b.p ?? 1)) best.set(id, t);
          }
          r.__terms = [...best.values()].sort((a, b) => (a.p ?? 1) - (b.p ?? 1));
          r.__comp = annot ? [...new Set(annot.compartments.filter((x) => String(x["Protein.Group"]) === String(r[col]))
            .flatMap((x) => String(x.compartments || "").split(";")).map((x) => x.trim()).filter(Boolean))] : [];
        }
        if (terms.length) cols.push({ key: "__terms", label: "Enriched terms", title: "Terms of this analysis's enrichment results that contain the protein, most significant first",
          val: (r) => r.__terms.length,
          fmt: (r) => (!r.__terms.length ? "—" : h("span", { title: r.__terms.map((t) => `${t.id ? `${t.id} ` : ""}${t.name} (${t.side || "—"}, adj. p ${fmtP(t.p)}; ${t.table})`).join("\n") },
            `${r.__terms.length}: `, r.__terms.slice(0, 3).map((t, i) => [i ? "; " : "", isGoId(t.id)
              ? h("a", { href: quickGo(t.id), target: "_blank", rel: "noopener", onclick: (e) => e.stopPropagation() }, t.name || t.id) : t.name || t.id]),
            r.__terms.length > 3 ? " …" : "")) });
        if (annot && annot.compartments.length) cols.push({ key: "__comp", label: "Compartments", val: (r) => r.__comp.join(", "),
          fmt: (r) => r.__comp.join(", ") || "—" });
      }
      body.className = "";
      put(body,
        mine.length ? dataTable({ cols, rows: mine, maxHeight: 240,
          onPick: k === "protein" ? (r) => proteinPanel(r, col, cur.node) : null }) : null,
        h("div", { class: "muted" }, mine.length ? `${mine.length} of ${ids.length} in this table${k === "protein" ? " · click a row for the protein's details" : ""}` : `None of the ${ids.length} is in this table.`,
          missing.length && mine.length ? ` · not in it: ${missing.slice(0, 5).join(", ")}${missing.length > 5 ? ` and ${missing.length - 5} more` : ""}` : ""));
    })().catch((e) => { body.className = ""; put(body, h("div", { class: "callout bad small" }, e.message)); });
    return box;
  }

  // The record of a selection put on the step it sets (node.picks): what was
  // picked, from which plots and tables, and how. A fork copies its steps'
  // records, so a branch's chain is the records of its steps from the top.
  function pickRecord(kind, mode, ids, extra) {
    const names = {};
    for (const id of ids) { const l = st.pick.sel[kind].get(id); if (l && l !== id) names[id] = l; }
    const from = [...st.pick.src[kind].values()].map((f) => {
      const t = tree().T[f.node];
      return { node: f.node, what: f.what || "", step: t ? (CAT[t.step] || {}).title || t.step : "", branch: t ? branchName(f.node) : "" };
    });
    return { kind, mode, n: ids.length, ids, ...(Object.keys(names).length ? { names } : {}), from,
      at: new Date().toISOString(), where: st.pickWhere === "fork" ? "new branch" : "in place", ...(extra || {}) };
  }

  // Put params on node id (in place, or on a copy of it and the steps below).
  function applyTo(id, params, label, extra, rec) {
    let target = id;
    if (st.pickWhere === "fork") {
      target = forkNode(id, true, params);
      st.config.nodes[target].label = label;
      if (rec) rec.forked_from = id;
    } else Object.assign(st.config.nodes[id].params, params);
    Object.assign(st.config.nodes[target], extra || {});
    finishPick(target, label, rec);
  }
  function finishPick(target, label, rec) {
    if (rec) { const n = st.config.nodes[target]; n.picks = [...(n.picks || []), { ...rec, label }]; }
    st.pick.clear();
    structureChanged(target);
    focusNode(target);
    const n = st.config.nodes[target];
    toast(`${label}: ${CAT[n.step].title} ${st.pickWhere === "fork" ? "on a new branch" : "changed in this branch"}. Run it to apply.`);
  }

  // A samples table for a node without one: its last runs.csv, or the report's runs.
  async function samplesRows(sid) {
    const ss = statusOf(sid);
    if (st.id && ss && ss.record && ss.dir) {
      const rows = await fetchTable(`${st.out_dir}/${ss.dir}/runs.csv`, ss.record.finished).catch(() => null);
      if (rows && rows.length) return rows.map((r) => newSampleRow(String(r.Run)));
    }
    const res = await attempt(() => api("POST", "/api/pio/runs", runsBody()), "Runs");
    if (res) keepFolders(res);
    return res && res.runs.length ? res.runs.map(newSampleRow) : null;
  }

  async function applyRuns(mode) {
    const sid = nearestSamples(pickFrom());
    if (!sid) return;
    const runs = [...st.pick.sel.run.keys()];
    const p = st.config.nodes[sid].params;
    const rows = p.samples ? clone(p.samples) : await samplesRows(sid);
    if (!rows || !current(rid)) { if (rows === null) toast("No runs to make a samples table from", "bad"); return; }
    const sel = new Set(runs);
    const unknown = runs.filter((r) => !rows.some((x) => x.run === r));
    for (const x of rows) {
      if (mode === "exclude") { if (sel.has(x.run)) x.include = false; } else x.include = sel.has(x.run);
    }
    const params = {
      samples: rows,
      force_keep: (p.force_keep || []).filter((r) => (mode === "exclude" ? !sel.has(r) : sel.has(r))),
      force_drop: (p.force_drop || []).filter((r) => mode === "exclude" || !sel.has(r)),
    };
    const n = runs.length - unknown.length;
    if (!n) { toast("None of these runs is in the samples table", "bad"); return; }
    if (unknown.length) toast(`Not in the samples table: ${unknown.slice(0, 3).join(", ")}${unknown.length > 3 ? "…" : ""}`, "warn");
    applyTo(sid, params, mode === "exclude" ? `Without ${n} run${n === 1 ? "" : "s"}` : `Only ${n} run${n === 1 ? "" : "s"}`, null,
      pickRecord("run", mode, runs.filter((r) => !unknown.includes(r)), unknown.length ? { not_found: unknown } : null));
  }

  // Put a new step stepId below node under, in this branch (the steps below
  // it on the way to "toward" move under the new one; without "toward", every
  // step below) or on a copy of that way down (a new branch).
  function insertStep(stepId, under, toward, params, label) {
    let path = null;
    for (let a = toward; a && a !== under; a = tree().T[a].parent) if (tree().T[a].parent === under) path = a;
    const kids = tree().T[under].children.filter((c) => tree().T[c].kind !== "plot");
    const fork = st.pickWhere === "fork";
    const below = path || (fork ? kids[0] : null);
    if (!fork && !path) return addNode(stepId, under, { insert: true, params });
    const id = addNode(stepId, under, { params, label: fork ? label : "" });
    if (below) {
      const moved = fork ? forkNode(below, true) : below;
      st.config.nodes[moved].parent = id;
    }
    return id;
  }

  // Whether the cluster's proteomeio lets the step take chosen proteins.
  const scoped = (sid) => ((CAT[sid] || {}).fields || []).some((f) => f.key === "proteins");
  // A Localization / STRING step (with its plots) for the selected protein
  // groups, beside the steps below the nearest node it fits under.
  function lookUpProteins(stepId) {
    const from = pickFrom();
    if (!from) return;
    let at = null;
    for (let a = from; a && !at; a = tree().T[a].parent) if (tree().T[a].kind !== "plot" && fitsBelow(stepId, a)) at = a;
    if (!at) { toast(`No step above this plot that a ${CAT[stepId].title} step can go below`, "bad"); return; }
    const ids = [...st.pick.sel.protein.keys()];
    const nid = addNode(stepId, at, { params: { proteins: "subset", subset: ids }, label: `${ids.length} selected` });
    setOrganismOf(st.config.nodes[nid], st.runOrganism || organismAbove(at));
    recompute();
    for (const pl of spec.plots) if ((pl.attach || []).includes(stepId)) addNode(pl.id, nid);
    st.pick.clear();
    structureChanged(nid);
    focusNode(nid);
    toast(`${CAT[stepId].title} step added for ${ids.length} protein group${ids.length === 1 ? "" : "s"}. Run it to see them.`);
  }

  // The selected protein groups as a named set ("name = ids:..." in the
  // Protein sets step above the plot; one is added below the peptide or
  // precursor filter when there is none).
  function saveAsSet() {
    const from = pickFrom();
    if (!from) return;
    const name = (prompt("Name of the protein set (letters, digits, _ . + -):") || "").trim();
    if (!name) return;
    if (!/^[A-Za-z0-9_.+-]{1,64}$/.test(name)) { toast("Set names: letters, digits, _ . + - only", "bad"); return; }
    const ids = [...st.pick.sel.protein.keys()];
    const line = `${name} = ids:${ids.join(",")}`;
    let sid = null;
    for (let a = from; a && !sid; a = tree().T[a].parent) if (st.config.nodes[a].step === "protein_sets") sid = a;
    if (sid) {
      const n = st.config.nodes[sid];
      const had = (n.params.sets || []).some((l) => l.split("=")[0].trim() === name);
      if (had && !confirm(`Replace the set ${name}?`)) return;
      n.params.sets = [...(n.params.sets || []).filter((l) => l.split("=")[0].trim() !== name), line];
      n.skip = false;
    } else {
      let at = null;
      for (const s of ["peptide_filter", "precursor_filter"]) {
        for (let a = from; a && !at; a = tree().T[a].parent) if (st.config.nodes[a].step === s && !st.config.nodes[a].skip) at = a;
        if (at) break;
      }
      for (let a = from; a && !at; a = tree().T[a].parent) if (st.config.nodes[a].step === "precursor_filter") at = a;
      if (!at) { toast("No precursor filter above this plot to add a Protein sets step below", "bad"); return; }
      sid = addNode("protein_sets", at, { insert: true, params: { sets: [line] } });
    }
    st.pick.clear();
    structureChanged(sid);
    focusNode(sid);
    toast(`Set ${name}: ${ids.length} protein group${ids.length === 1 ? "" : "s"} in the Protein sets step. Run it to apply.`);
  }

  // Proteins: before quantification, the Manual protein removal step (the
  // data itself); after, the Feature cut (hidden from the results).
  function applyProteins(mode, e) {
    const from = pickFrom();
    if (!from) return;
    const before = proteinStage() === "before";
    const stepId = before ? "protein_select" : "feature_cut";
    const ids = [...st.pick.sel.protein.keys()];
    const n = ids.length;
    const label = `${mode === "exclude" ? "Without" : "Only"} ${n} protein group${n === 1 ? "" : "s"}${before ? " (data)" : ""}`;
    const rec = pickRecord("protein", mode, ids, { stage: before ? "before quantification / DE fit" : "after quantification / DE fit" });
    const paramsFor = (p, skipped) => {
      const sel = new Set(ids);
      const out = mode === "exclude"
        ? { drop_proteins: [...new Set([...(p.drop_proteins || []), ...ids])] }
        : { only_proteins: ids, drop_proteins: (p.drop_proteins || []).filter((x) => !sel.has(x)) };
      // A skipped feature cut is turned on without an automatic cut.
      if (skipped && !before) out.feature_cut_mode = "none";
      return out;
    };
    const go = (id) => {
      const node = st.config.nodes[id];
      applyTo(id, paramsFor(node.params, node.skip), label, { skip: false }, rec);
    };
    for (let a = from; a; a = tree().T[a].parent) if (st.config.nodes[a].step === stepId) return go(a);
    if (before) {
      // None above: add one where contaminants are removed (or as close as the branch allows).
      let at = null;
      for (const s of ["contaminants", "peptide_filter", "precursor_filter"]) {
        for (let a = from; a && !at; a = tree().T[a].parent) if (st.config.nodes[a].step === s) at = a;
        if (at) break;
      }
      if (!at) { toast("No contaminant or precursor filter step above this plot to add the removal below", "bad"); return; }
      finishPick(insertStep("protein_select", at, from, { drop_proteins: [], only_proteins: [], ...paramsFor({}, false) }, label), label, rec);
      return;
    }
    const below = subtree(from).filter((x) => st.config.nodes[x].step === "feature_cut");
    if (below.length === 1) return go(below[0]);
    if (below.length > 1) {
      const r = e && e.target ? e.target.getBoundingClientRect() : { left: 200, bottom: 200 };
      contextMenu(r.left, r.bottom + 4, below.map((x) => ({
        label: `Feature cut ${x}${branchName(x) ? ` (${branchName(x)})` : ""}`, onclick: () => go(x) })));
      return;
    }
    // No feature cut in this branch: add one below the plot's step.
    finishPick(insertStep("feature_cut", from, null,
      { feature_cut_mode: "none", drop_proteins: [], only_proteins: [], ...paramsFor({}, false) }, label), label, rec);
  }
  // The selections that set this branch: the records (node.picks) of this
  // step and the steps above it, top first.
  function picksBlock(id) {
    const chain = [];
    const up = [];
    for (let a = id; a; a = tree().T[a] && tree().T[a].parent) up.unshift(a);
    for (const a of up) for (const r of st.config.nodes[a].picks || []) chain.push([a, r]);
    if (!chain.length) return null;
    const link = (x, text) => (tree().T[x] ? h("button", { class: "link small", title: "Show this step", onclick: () => select(x) }, text) : h("span", { class: "muted" }, `${text} (deleted)`));
    const verb = (r) => `${r.mode === "exclude" ? "Excluded" : "Kept only"} ${r.n} ${kindName(r.kind, r.n)}`;
    return h("details", { class: "small", style: "margin-bottom:8px" },
      h("summary", {}, h("b", {}, `Selections in this branch (${chain.length})`),
        h("span", { class: "muted" }, ` · ${chain.map(([, r]) => r.label || verb(r)).join(" → ")}`)),
      h("ol", { style: "margin:6px 0 0; padding-left:20px" }, chain.map(([a, r]) => h("li", { style: "margin-bottom:6px" },
        h("div", {}, h("b", {}, verb(r)), r.stage ? ` (${r.stage})` : "", " in ",
          link(a, `${(CAT[st.config.nodes[a].step] || {}).title || st.config.nodes[a].step} ${a}`),
          r.where === "new branch" ? [" · new branch", r.forked_from ? [" from ", link(r.forked_from, r.forked_from)] : null] : " · changed in place",
          r.at ? h("span", { class: "muted" }, ` · ${fmtTime(r.at)}`) : null),
        h("div", { class: "muted" }, "Picked in ", (r.from && r.from.length ? r.from : [{}]).map((f, i) => [i ? "; " : "",
          f.node ? [f.what || "results", " of ", link(f.node, `${f.step || ""} ${f.node}`.trim()), f.branch ? ` (${f.branch})` : ""] : "an unrecorded place"])),
        r.not_found && r.not_found.length ? h("div", { class: "muted" }, `Not in the samples table, so left as they were: ${r.not_found.join(", ")}`) : null,
        h("details", {}, h("summary", { class: "muted" }, `The ${kindName(r.kind, 2)}`),
          h("div", { class: "mono", style: "max-height:160px; overflow:auto; white-space:pre-wrap" },
            r.ids.map((x) => (r.names && r.names[x] ? `${x} (${r.names[x]})` : x)).join("\n")),
          h("button", { class: "small link", onclick: () => navigator.clipboard.writeText(r.ids.join("\n")).then(() => toast(`Copied ${r.ids.length}`), () => toast("Could not copy", "bad")) }, "Copy"))))));
  }

  // The label of a node's branch (its own or the nearest labelled ancestor's).
  const branchName = (id) => { for (let a = id; a; a = tree().T[a].parent) if (st.config.nodes[a].label) return st.config.nodes[a].label; return ""; };

  // -- one protein: UniProt, the enriched terms it is in, its values ---------------------

  // Enrichment tables of the analysis's run steps, read once per version.
  const termTables = new Map();
  async function enrichedTerms() {
    const out = [];
    for (const ss of st.status.nodes || []) {
      const rec = ss.record;
      if (!rec || !/enrich/.test(ss.step || "") || !["current", "stale"].includes(ss.state)) continue;
      for (const t of (rec.manifest || {}).tables || []) {
        if (!/^(rna_)?(enrich|gsea)_/.test(t.file)) continue;
        const path = `${nodeDir(ss)}/${t.file}`, key = `${path}@${rec.finished}`;
        if (!termTables.has(key)) termTables.set(key, fetchTable(path, rec.finished).catch(() => []));
        const rows = await termTables.get(key);
        if (!rows.length) continue;
        const c = termCols(rows[0]);
        if (!c.genes) continue;
        for (const r of rows) out.push({ id: c.id ? String(r[c.id]) : "", name: c.name ? String(r[c.name]) : "", p: c.p ? r[c.p] : null,
          nes: r.NES ?? null, genes: new Set(String(r[c.genes] ?? "").split(/[\/,;]\s*/).map((g) => g.trim().toLowerCase()).filter(Boolean)),
          table: t.title || t.file, side: termSide(t.file, r),
          node: ss.id, step: ss.step });
      }
    }
    return out;
  }

  // Localization & complexes steps' tables, read once per version: {compartments:
  // [{group, gene, compartments, node}], complexes: [{key, node, table, members}]}.
  const annotTables = new Map();
  async function annotations() {
    const out = { compartments: [], complexes: [] };
    const get = (path, v) => {
      const k = `${path}@${v}`;
      if (!annotTables.has(k)) annotTables.set(k, fetchTable(path, v).catch(() => []));
      return annotTables.get(k);
    };
    for (const ss of st.status.nodes || []) {
      const rec = ss.record;
      if (!rec || ss.step !== "annotate" || !["current", "stale"].includes(ss.state)) continue;
      const dir = nodeDir(ss), files = ((rec.manifest || {}).tables || []).map((t) => t.file);
      if (files.includes("protein_compartments.tsv"))
        for (const r of await get(`${dir}/protein_compartments.tsv`, rec.finished)) out.compartments.push({ ...r, node: ss.id });
      for (const f of files) {
        const m = /^complex_members_(.+)\.tsv$/.exec(f);
        if (!m) continue;
        const [members, table] = await Promise.all([get(`${dir}/${f}`, rec.finished), get(`${dir}/complexes_${m[1]}.tsv`, rec.finished)]);
        out.complexes.push({ key: m[1], node: ss.id, members, table });
      }
    }
    return out;
  }

  // The protein panel of a table row at a node: its terms and values come from this analysis.
  const proteinPanel = (row, col, node) => showProtein(row, col, {
    terms: enrichedTerms,
    annotations,
    values: async (group) => {
      const r = await api("GET", `/api/pio/${st.id}/protein?${new URLSearchParams({ node, q: group })}`);
      return r.protein ? proteinPlot(r) : null;
    } });

  // One protein across samples (quantified and, below a correction, corrected).
  function proteinLookup(id) {
    const out = h("div", { class: "small muted" });
    const q = h("input", { type: "text", placeholder: "protein accession or gene", style: "max-width:240px",
      onkeydown: (e) => { if (e.key === "Enter") go(); } });
    const go = async () => {
      if (!q.value.trim()) return;
      put(out, h("span", { class: "spinner" }), " Reading…");
      let r;
      try { r = await api("GET", `/api/pio/${st.id}/protein?${new URLSearchParams({ node: id, q: q.value.trim() })}`); }
      catch (e) { put(out, h("div", { class: "callout bad small" }, e.message)); return; }
      if (!r.protein) { put(out, "No protein matches."); return; }
      put(out,
        r.matches.length > 1 ? h("div", { class: "row small", style: "margin-bottom:6px" }, "Matches:",
          r.matches.slice(0, 8).map((x) => h("button", { class: "link small", onclick: () => { q.value = x.protein; go(); } }, `${x.gene || x.protein}`))) : null,
        proteinPlot(r));
    };
    return h("div", { class: "panel", style: "margin-top:14px" },
      h("h2", {}, "Look up a protein"),
      h("div", { class: "row" }, q, h("button", { class: "small", onclick: go }, "Show")), out);
  }

  function proteinPlot(r) {
    const series = [["quant", "quant_se", "quantified"], ["corrected", "corrected_se", "corrected"]].filter(([k]) => r[k]);
    const samples = r.samples || [];
    const conds = [...new Set(samples.map((s) => s.Condition))].sort();
    const W = 560, H = 260, M = { l: 48, r: 12, t: 16, b: 58 };
    const vals = series.flatMap(([k]) => Object.values(r[k]).filter((x) => x !== null)).map((x) => x / Math.LN2);
    if (!vals.length) return h("div", {}, "No values.");
    const lo = Math.min(...vals), hi = Math.max(...vals), pad = (hi - lo || 1) * 0.1;
    const y = (x) => M.t + (1 - (x - lo + pad) / (hi - lo + 2 * pad)) * (H - M.t - M.b);
    const band = (W - M.l - M.r) / conds.length;
    const ns = "http://www.w3.org/2000/svg";
    const el = (tag, attrs, text) => { const e = document.createElementNS(ns, tag); for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v); if (text !== undefined) e.textContent = text; return e; };
    const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, class: "protein-plot", role: "img", "aria-label": `${r.protein} by condition` });
    for (const t of niceTicks(lo - pad, hi + pad, 5)) {
      svg.append(el("line", { x1: M.l, x2: W - M.r, y1: y(t), y2: y(t), class: "grid" }), el("text", { x: M.l - 6, y: y(t) + 4, "text-anchor": "end", class: "tick" }, fmtNum(t)));
    }
    conds.forEach((c, i) => {
      const cx = M.l + band * (i + 0.5);
      svg.append(el("text", { x: cx, y: H - M.b + 16, "text-anchor": "middle", class: "tick" }, c.length > 16 ? `${c.slice(0, 15)}…` : c));
      series.forEach(([k, sek], j) => {
        const pts = samples.filter((s) => s.Condition === c).map((s) => ({ v: r[k][s.RunID], se: (r[sek] || {})[s.RunID], s, obs: r.observed ? r.observed[s.RunID] !== null && r.observed[s.RunID] !== undefined : true }))
          .filter((p) => p.v !== null && p.v !== undefined);
        const off = series.length > 1 ? (j - 0.5) * band * 0.35 : 0;
        pts.forEach((p, idx) => {
          const x = cx + off + (idx - (pts.length - 1) / 2) * Math.min(6, band * 0.3 / Math.max(pts.length, 1));
          if (p.se) svg.append(el("line", { x1: x, x2: x, y1: y((p.v + p.se) / Math.LN2), y2: y((p.v - p.se) / Math.LN2), class: `err s${j}` }));
          const dot = el("circle", { cx: x, cy: y(p.v / Math.LN2), r: 3.4, class: `dot s${j}${p.obs ? "" : " imputed"}` });
          dot.append(el("title", {}, `${p.s.Run}\n${series[j][2]}: ${(p.v / Math.LN2).toFixed(2)} log2${p.se ? ` ± ${(p.se / Math.LN2).toFixed(2)}` : ""}${p.obs ? "" : "\nnot observed (imputed by quantification)"}`));
          svg.append(dot);
        });
      });
    });
    svg.append(el("text", { x: 12, y: H / 2, transform: `rotate(-90 12 ${H / 2})`, "text-anchor": "middle", class: "tick" }, "log2 abundance"));
    return h("div", {},
      h("div", { class: "small", style: "margin:6px 0" }, h("b", {}, r.protein), r.matches[0] && r.matches[0].gene ? ` (${r.matches[0].gene})` : "",
        h("span", { class: "muted" }, `  ·  ${series.map(([, , l], j) => `${j ? "orange" : "blue"}: ${l}`).join(", ")}; hollow: not observed`)),
      svg);
  }

  // -- actions ---------------------------------------------------------------------------
  const body = (extra) => ({ name: st.name, out_dir: st.out_dir, run_id: st.run_id, resources: st.resources, config: st.config, where: st.where, ...extra });

  function adopt(r) {
    const first = !st.id;
    st.status = r.status || {};
    st.config = normTree(r.params.config, CAT);
    st.saved = stable(st.config);
    if (first) { location.hash = `#/analysis/${r.id}${st.sel ? `/${st.sel}` : ""}`; return; }
    refreshDraftState();
    drawAll();
  }

  function preflight() {
    if (!st.name) { toast("Give the analysis a name", "bad"); return false; }
    if (!report().startsWith("/")) { toast("Choose the DIA-NN report", "bad"); return false; }
    if (!/^[/~]/.test(st.out_dir) || (!isLocal() && !st.out_dir.startsWith("/"))) { toast("Choose the output folder", "bad"); return false; }
    return true;
  }

  async function save(e) {
    if (!preflight()) return false;
    const btn = e && e.target;
    if (btn) btn.disabled = true;
    const r = await attempt(() => api("POST", "/api/pio/save", body()), "Save");
    if (btn) btn.disabled = false;
    if (r && current(rid)) { toast("Saved", "ok"); adopt(r); return true; }
    return false;
  }

  async function submit(runSpec, btn) {
    if (!preflight()) return;
    // Warn when differential abundance would run without two conditions.
    const reads = (x) => { const n = tree().T[x]; return !!n && n.active && (n.step === "de_fit" || !!n.providers.de); };
    const targets = runSpec.nodes || (runSpec.through ? [runSpec.through] : tree().order);
    const de = targets.some(reads);
    const sid = nearestSamples(targets.find(reads) || targets[0])
      || Object.keys(st.config.nodes).find((x) => st.config.nodes[x].step === "samples");
    if (de && sid && conditionsAt(sid).length < 2 && isMx() === false
      && !confirm("Fewer than two conditions are assigned, so there will be no differential abundance. Run anyway?")) return;
    const replace = replaces();
    if (replace && !confirm(`The automatic update ${isLocal() ? `(process ${st.status.job_id})` : `(Slurm job ${st.status.job_id})`} is still ${st.status.state}. Stop it and run with these settings? Later interim reports still start updates.`)) return;
    if (btn) btn.disabled = true;
    const r = await attempt(() => api("POST", "/api/pio/submit", body({ run: runSpec, replace })), "Run");
    if (btn) btn.disabled = false;
    if (r && current(rid)) {
      toast(isLocal() ? "Copying the report from the cluster, then running here" : `Submitted job ${r.job_id}`, "ok");
      adopt(r);
      if (log) log.reset();
    }
  }

  async function cancel() {
    const what = st.status.state === "fetching" ? "copying the report"
      : isLocal() ? `process ${st.status.job_id}` : `Slurm job ${st.status.job_id}`;
    if (!confirm(`Cancel ${what}? The step it is running keeps its previous outputs.`)) return;
    const r = await attempt(() => api("POST", `/api/pio/${st.id}/cancel`), "Cancel");
    if (r && current(rid)) { st.status = r.status || {}; refreshDraftState(); drawAll(); }
  }

  async function forget() {
    if (!confirm(`Remove this analysis from the list? Its files ${isLocal() ? "on this computer" : "on the cluster"} are kept.`)) return;
    await attempt(() => api("DELETE", `/api/pio/${st.id}`));
    location.hash = "#/analysis";
  }

  function drawAll() {
    drawHead();
    drawFlow();
    drawParams();
    drawOutput(true);
    drawTabs();
  }

  const flowSigOf = () => stable((st.status.nodes || []).map((x) => [x.id, x.state, x.dir, x.record && x.record.finished]).concat([active()]));
  const refresh = async () => {
    if (!st.id || S.conn.status !== "connected") return;
    const r = await attempt(() => api("GET", `/api/pio/${st.id}`));
    if (!r || !current(rid)) return;
    st.status = r.status || {};
    refreshDraftState();
    drawHead();
    const sig = flowSigOf();
    if (sig !== st.flowSig) { st.flowSig = sig; drawFlow(); }
    drawOutput(false);
    if (st.nodeLogPoll && active()) st.nodeLogPoll();
  };

  // Keyboard: [ and ] move up / down the branch when not typing.
  const onKey = (e) => {
    if (!view.contains(grid) || /^(INPUT|SELECT|TEXTAREA)$/.test((document.activeElement || {}).tagName || "") || e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.key === "[" || e.key === "]") {
      const t = e.key === "[" ? prevNode(st.sel) : nextNode(st.sel);
      if (t) { select(t); focusNode(t); }
    }
  };
  document.addEventListener("keydown", onKey);
  const stopKeys = setInterval(() => { if (!current(rid)) { document.removeEventListener("keydown", onKey); clearInterval(stopKeys); } }, 1000);

  st.sel = nodeId && nodeId in st.config.nodes ? nodeId : rootId();
  remember(st.sel);
  drawAll();
  focusNode(st.sel);
  if (!st.id) { if (report().startsWith("/")) loadRuns(true); return; }
  dl.draw();
  if (report().startsWith("/")) loadRuns(false);
  st.flowSig = flowSigOf();
  await refresh();
  if (!current(rid)) return;
  log.poll();
  every(5000, () => { if (active()) { refresh(); if (jobLog.open) log.poll(); } });
  every(60000, () => {
    if (!active()) { refresh(); if (jobLog.open) log.poll(); }
    if (st.reportMissing && !files) loadRuns(false);
  });
  jobLog.addEventListener("toggle", () => { if (jobLog.open) log.poll(); });
}
