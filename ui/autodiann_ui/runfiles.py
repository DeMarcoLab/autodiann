"""Per-raw-file status of a run: how far each file has got through autodiann
and the run's live proteomeio analysis.

One remote script reads autodiann's state lists (and the live analysis's
input lists, written by its job: pio.job_script); classify() turns them,
with the run's and the analysis's job state, into one state per file:

  collecting  seen, but still being written or copied (not yet stable)
  stable      complete, waiting for DIA-NN
  searching   in the DIA-NN batch running now
  processed   searched by DIA-NN (its .quant exists), not yet in the interim report
  reporting   being added to the interim report now
  in_report   in the interim report, not yet analysed
  analysing   in the report the live analysis job is analysing now
  analysed    in the report the live analysis last finished successfully
  qc          a QC run (blank or standard) searched for QC only, kept out of
              the reports (QC_IN_FINAL=false, or standards with their own library)
"""

from shlex import quote

from .remote import script, _json_or

STATES = ("collecting", "stable", "searching", "processed", "reporting", "in_report",
          "analysing", "analysed", "qc")
_MARK = "#== "

# Lists read from OUT_DIR/.autodiann_state (key: file name).
_STATE_LISTS = {
    "seen": "file_sizes.txt", "stable": "stable_files.txt",
    "processed": "processed_files.txt", "batch": "process_batch.txt",
    "preprocessed": "preprocess_files.txt", "prebatch": "preprocess_batch.txt",
    "interim": "interim_files.txt", "in_report": "interim_report_files.txt",
    "interim_n": "interim_n", "stagemap": "staged_map.tsv", "qc": "qc_processed.txt",
}


def _body(out_dir, analysis_dir):
    o = out_dir.rstrip("/")
    lines = [f'o={quote(o)}; s="$o/.autodiann_state"; a={quote((analysis_dir or "").rstrip("/"))}',
             f'sec() {{ echo "{_MARK}$1"; [ -f "$2" ] && cat "$2"; echo; }}']
    lines += [f'sec {k} "$s/{f}"' for k, f in _STATE_LISTS.items()]
    lines += [
        f'echo "{_MARK}has"; [ -f "$s/stable_files.txt" ] && echo stable_list; '
        '[ -f "$o/interim/report.parquet" ] && echo interim_report; '
        '[ -f "$o/final/report.parquet" ] && echo final_report',
        'if [ -n "$a" ]; then',
        '  sec analysed "$a/.inputs_done.txt"; sec analysing "$a/.inputs_running.txt"',
        '  sec pio_status "$a/.pio_status.json"',
        '  j=$(grep -o \'"job_id": *"[0-9]*"\' "$a/.pio_status.json" 2>/dev/null | grep -o \'[0-9][0-9]*\')',
        f'  echo "{_MARK}pio_queue"; [ -n "$j" ] && squeue -h -j "$j" -o %T 2>/dev/null',
        'fi',
    ]
    return "\n".join(lines) + "\n"


def parse(text):
    """{section: [non-empty lines]} from the script's output."""
    out, cur = {}, None
    for line in text.splitlines():
        if line.startswith(_MARK):
            cur = out.setdefault(line[len(_MARK):].strip(), [])
        elif cur is not None and line.strip():
            cur.append(line.rstrip("\n"))
    return out


def read(conn, out_dir, analysis_dir="", timeout=60):
    _, out, _ = conn.run(script(_body(out_dir, analysis_dir)), timeout=timeout)
    return parse(out.decode(errors="replace"))


def _name(path, stagemap):
    """Display name: the raw file's basename (a staged copy's source's)."""
    src = stagemap.get(path, path)
    return src.rstrip("/").rsplit("/", 1)[-1]


def classify(lists, run_summary=None, analysis_running=False):
    """Files in acquisition-then-processing order, each {name, path, state},
    plus counts per state. run_summary: the run's summary (server.summarize);
    analysis_running: the live analysis's job is running now."""
    sm = run_summary or {}
    stagemap = {}
    for line in lists.get("stagemap", []):
        staged, _, src = line.partition("\t")
        if src:
            stagemap[staged] = src
    seen = [ln.split("\t", 1)[0] for ln in lists.get("seen", [])]
    sets = {k: set(lists.get(k, [])) for k in
            ("stable", "processed", "batch", "preprocessed", "prebatch", "interim",
             "in_report", "analysed", "analysing", "qc")}
    processed = lists.get("processed", [])
    # Runs from before autodiann kept interim_report_files.txt: the interim
    # report holds the first interim_n processed files (the list only grows).
    if not lists.get("in_report") and lists.get("interim_n"):
        try:
            n = int((lists.get("interim_n") or ["0"])[0])
        except ValueError:
            n = 0
        if "interim_report" in lists.get("has", []):
            sets["in_report"] = set(processed[:n])
    active = bool(sm.get("active"))
    step = sm.get("step", "") if active else ""
    # The interim report is made by a job of its own, whose state the summary
    # has already checked against the queue.
    interim_running = (sm.get("interim") or {}).get("state") == "running"
    stable_known = "stable_list" in lists.get("has", [])

    def state(f):
        if f in sets["qc"]:
            return "qc"
        if f in sets["analysed"]:
            return "analysed"
        if analysis_running and f in sets["analysing"]:
            return "analysing"
        if f in sets["in_report"]:
            return "in_report"
        if interim_running and f in sets["interim"]:
            return "reporting"
        if f in sets["processed"]:
            return "processed"
        if step.startswith("Processing") and f in sets["batch"]:
            return "searching"
        if step.startswith("Pre-processing") and f in sets["prebatch"] and f not in sets["preprocessed"]:
            return "searching"
        if f in sets["stable"] or not stable_known:
            return "stable"
        return "collecting"

    order, have = [], set()
    for f in processed + lists.get("qc", []) + seen:
        if f not in have:
            have.add(f)
            order.append(f)
    files = [{"name": _name(f, stagemap), "path": stagemap.get(f, f), "state": state(f)}
             for f in order]
    counts = {s: 0 for s in STATES}
    for x in files:
        counts[x["state"]] += 1
    return {"files": files, "counts": counts, "stable_known": stable_known}


def analysis_job(lists):
    """(state, running) of the live analysis's job from its status file and
    the Slurm queue."""
    st = _json_or("\n".join(lists.get("pio_status", [])), {}) or {}
    q = (lists.get("pio_queue") or [""])[0].strip()
    if q:
        running = q in ("RUNNING", "COMPLETING")
        return ("running" if running else "queued"), running
    state = st.get("state") or ""
    if state in ("queued", "running"):
        return "lost", False  # recorded as going, but no longer in the queue
    return state, False
