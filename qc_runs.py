#!/usr/bin/env python3
"""Per-run QC for autodiann: blanks and standards acquired with the samples.

Runs whose names match QC_STANDARDS / QC_BLANKS (autodiann.conf) are QC runs;
every other run is a sample. After each processing batch, autodiann.sh calls
`ingest`, which reads the batch's DIA-NN per-run stats (report.stats.tsv),
records one row per run in OUT_DIR/qc/runs.tsv, checks QC runs against their
thresholds and writes an alert (OUT_DIR/qc/alerts/<run>.json) for each new
failure, for email_notify.py. Rows carry the run's acquisition time, read from
the raw data itself, so plots follow the acquisition sequence whatever order
the runs were searched in.

Usage:
  qc_runs.py classify --env ENV          # stdin: paths; stdout: kind<TAB>path
  qc_runs.py ingest --env ENV --batch LIST [--report-dir DIR]
                                         # stdout: status<TAB>run<TAB>kind<TAB>failures<TAB>alert
  qc_runs.py backfill --env ENV [--conf CONF] [--report PATH] [--force]
  qc_runs.py summary --env ENV [--conf CONF]   # JSON: rows, thresholds, patterns
  qc_runs.py acquired RAW...             # acquisition times (for checking)

Counts and stats need only the standard library. Carryover (blanks) and
backfill from a report need pandas and pyarrow; without them carryover is
left blank, with a note.
"""

import argparse
import datetime as dt
import fnmatch
import json
import os
import re
import sqlite3
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from email_notify import load_env_file  # noqa: E402

RAW_EXT = (".raw", ".d", ".mzml", ".wiff", ".wiff2", ".dia")
STATS_COLS = {  # report.stats.tsv column -> runs.tsv column
    "Precursors.Identified": "precursors",
    "Proteins.Identified": "proteins",
    "Total.Quantity": "total_quantity",
    "MS1.Signal": "ms1_signal",
    "MS2.Signal": "ms2_signal",
    "FWHM.RT": "fwhm_rt",
    "Median.Mass.Acc.MS1": "mass_acc_ms1",
    "Median.Mass.Acc.MS2": "mass_acc_ms2",
    "Median.RT.Prediction.Acc": "rt_pred_acc",
}
COLUMNS = ["run", "kind", "path", "acquired_at", "time_source", "processed_at", "source",
           *STATS_COLS.values(), "carryover", "carryover_refs", "status", "failures", "note"]
INTENSITY = {"ms1_signal": "MS1 signal", "ms2_signal": "MS2 signal",
             "total_quantity": "total precursor quantity"}
# (kind, env key, runs.tsv column, direction, label)
CHECKS = [
    ("standard", "QC_STD_MIN_PRECURSORS", "precursors", "min", "precursors"),
    ("standard", "QC_STD_MIN_PROTEINS", "proteins", "min", "protein groups"),
    ("standard", "QC_STD_MIN_INTENSITY", "intensity", "min", "intensity"),
    ("blank", "QC_BLANK_MAX_PRECURSORS", "precursors", "max", "precursors"),
    ("blank", "QC_BLANK_MAX_PROTEINS", "proteins", "max", "protein groups"),
    ("blank", "QC_BLANK_MAX_INTENSITY", "intensity", "max", "intensity"),
    ("blank", "QC_BLANK_MAX_CARRYOVER", "carryover", "max", "carryover"),
]


# ---------------------------------------------------------------------------
# run names and kinds
# ---------------------------------------------------------------------------

def run_name(path):
    """DIA-NN's run name for a raw file: its basename without the extension."""
    base = os.path.basename(str(path).rstrip("/\\"))
    low = base.lower()
    for ext in RAW_EXT:
        if low.endswith(ext):
            return base[: -len(ext)]
    return base


def _matches(name, pattern):
    if any(c in pattern for c in "*?["):
        return fnmatch.fnmatch(name.lower(), pattern.lower())
    return pattern.lower() in name.lower()


def kind_of(name, standards, blanks):
    """'blank', 'standard' or 'sample' for run or file name `name`.
    standards / blanks: lists of patterns. A name matching both is a blank."""
    base = os.path.basename(str(name).rstrip("/\\"))
    if any(_matches(base, p) for p in blanks):
        return "blank"
    if any(_matches(base, p) for p in standards):
        return "standard"
    return "sample"


def patterns(env):
    return env.get("QC_STANDARDS", "").split(), env.get("QC_BLANKS", "").split()


# ---------------------------------------------------------------------------
# acquisition time
# ---------------------------------------------------------------------------

_FILETIME_EPOCH = dt.datetime(1601, 1, 1, tzinfo=dt.timezone.utc)
_SANE = (dt.datetime(1995, 1, 1, tzinfo=dt.timezone.utc), dt.datetime(2100, 1, 1, tzinfo=dt.timezone.utc))


def _iso(t):
    return t.isoformat(timespec="seconds")


def thermo_time(path):
    """Acquisition start of a Thermo .raw: the audit start time (a Windows
    FILETIME, UTC) in its Finnigan file header, at byte 40 after the magic
    0xA101, the UTF-16 signature "Finnigan", four words and the version."""
    with open(path, "rb") as f:
        head = f.read(48)
    if len(head) < 48 or struct.unpack_from("<H", head, 0)[0] != 0xA101 \
            or head[2:18].decode("utf-16-le", "replace") != "Finnigan":
        return None
    ticks = struct.unpack_from("<Q", head, 40)[0]
    t = _FILETIME_EPOCH + dt.timedelta(microseconds=ticks // 10)
    return t if _SANE[0] < t < _SANE[1] else None


def bruker_time(path):
    tdf = os.path.join(path, "analysis.tdf")
    if not os.path.isfile(tdf):
        return None
    con = sqlite3.connect("file:%s?mode=ro" % tdf, uri=True)
    try:
        row = con.execute("SELECT Value FROM GlobalMetadata WHERE Key='AcquisitionDateTime'").fetchone()
    finally:
        con.close()
    return _parse_time(row[0]) if row and row[0] else None


def mzml_time(path):
    with open(path, "rb") as f:
        head = f.read(1 << 18).decode("utf-8", "replace")
    m = re.search(r"<run\b[^>]*\bstartTimeStamp=\"([^\"]+)\"", head)
    return _parse_time(m.group(1)) if m else None


def _parse_time(s):
    s = s.strip().replace("Z", "+00:00")
    try:
        t = dt.datetime.fromisoformat(s)
    except ValueError:
        m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?([+-]\d\d:?\d\d)?", s)
        if not m:
            return None
        t = dt.datetime.fromisoformat(m.group(1) + (m.group(3) or ""))
    if t.tzinfo is None:
        t = t.astimezone()  # naive: the cluster's local time
    return t


def acquired_at(path):
    """(ISO time, source) of the start of acquisition of raw file `path`;
    source is the instrument format, or 'file' for the fallback (mtime)."""
    low = str(path).lower().rstrip("/")
    t, src = None, ""
    try:
        if low.endswith(".raw"):
            t, src = thermo_time(path), "thermo"
        elif low.endswith(".d"):
            t, src = bruker_time(path), "bruker"
        elif low.endswith(".mzml"):
            t, src = mzml_time(path), "mzml"
        else:
            t, src = None, ""
    except (OSError, sqlite3.Error, struct.error, ValueError):
        t = None
    if t is not None:
        return _iso(t), src
    try:
        st = os.stat(path)
    except OSError:
        return "", ""
    return _iso(dt.datetime.fromtimestamp(st.st_mtime).astimezone()), "file"


# ---------------------------------------------------------------------------
# state files
# ---------------------------------------------------------------------------

class Paths:
    def __init__(self, out_dir):
        self.out = Path(out_dir)
        self.qc = self.out / "qc"
        self.runs = self.qc / "runs.tsv"
        self.prec = self.qc / "precursors"
        self.alerts = self.qc / "alerts"
        self.status = self.qc / "status.json"
        self.state = self.out / ".autodiann_state"


def stage_map(paths):
    """{pipeline path: real raw path} for staged copies of duplicate names."""
    m = {}
    try:
        for line in (paths.state / "staged_map.tsv").read_text().splitlines():
            a, _, b = line.partition("\t")
            if b:
                m[a] = b
    except OSError:
        pass
    return m


def read_rows(paths):
    rows = {}
    try:
        lines = paths.runs.read_text().splitlines()
    except OSError:
        return rows
    if not lines:
        return rows
    head = lines[0].split("\t")
    for line in lines[1:]:
        vals = line.split("\t")
        r = dict(zip(head, vals + [""] * (len(head) - len(vals))))
        if r.get("run"):
            rows[r["run"]] = r
    return rows


def _clean(v):
    return "" if v is None else str(v).replace("\t", " ").replace("\n", " ")


def write_rows(paths, rows):
    paths.qc.mkdir(parents=True, exist_ok=True)
    order = sorted(rows.values(), key=lambda r: (r.get("acquired_at") or "~", r["run"]))
    tmp = paths.runs.with_name(paths.runs.name + ".tmp.%d" % os.getpid())
    with open(tmp, "w") as f:
        f.write("\t".join(COLUMNS) + "\n")
        for r in order:
            f.write("\t".join(_clean(r.get(c, "")) for c in COLUMNS) + "\n")
    os.replace(tmp, paths.runs)


def write_status(paths, rows):
    qc = [r for r in rows.values() if r.get("kind") in ("standard", "blank")]
    failed = sorted((r for r in qc if r.get("status") == "fail"), key=lambda r: r.get("acquired_at", ""))
    s = {"n_standards": sum(r["kind"] == "standard" for r in qc),
         "n_blanks": sum(r["kind"] == "blank" for r in qc),
         "n_failed": len(failed),
         "last_failed": ({"run": failed[-1]["run"], "kind": failed[-1]["kind"],
                          "failures": failed[-1].get("failures", "")} if failed else None)}
    tmp = paths.status.with_name("status.json.tmp")
    tmp.write_text(json.dumps(s) + "\n")
    os.replace(tmp, paths.status)


# ---------------------------------------------------------------------------
# metrics
# ---------------------------------------------------------------------------

def read_stats(path):
    """{run name: {runs.tsv column: value, 'path': File.Name}} from a DIA-NN
    report.stats.tsv."""
    out = {}
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return out
    if not lines:
        return out
    head = lines[0].split("\t")
    for line in lines[1:]:
        r = dict(zip(head, line.split("\t")))
        fn = r.get("File.Name", "")
        if not fn:
            continue
        row = {"path": fn}
        for k, col in STATS_COLS.items():
            row[col] = _num_str(r.get(k, ""))
        out[run_name(fn)] = row
    return out


def _num_str(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return ""
    return str(int(x)) if x == int(x) and abs(x) < 1e15 else "%.6g" % x


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _deps():
    try:
        import pandas  # noqa: F401
        import pyarrow.parquet  # noqa: F401
        return True
    except ImportError:
        return False


def read_report(path, runs=None):
    """Identifications of `runs` (all if None) from a DIA-NN report.parquet:
    Run, Precursor.Id, Precursor.Quantity, Q.Value, Protein.Group, PG.Q.Value."""
    import pyarrow.parquet as pq
    names = pq.ParquetFile(path).schema_arrow.names
    cols = [c for c in ("Run", "Precursor.Id", "Precursor.Quantity", "Q.Value",
                        "Protein.Group", "PG.Q.Value") if c in names]
    filt = [("Run", "in", sorted(runs))] if runs else None
    df = pq.read_table(path, columns=cols, filters=filt).to_pandas()
    df["Run"] = df["Run"].astype(str)
    return df


def save_precursors(paths, df, qvalue):
    """Per-run precursor quantities (q <= qvalue, with a protein group) to
    qc/precursors/<run>.parquet, for carryover."""
    paths.prec.mkdir(parents=True, exist_ok=True)
    d = df[(df["Q.Value"] <= qvalue) & (df["Precursor.Quantity"] > 0)]
    if "Protein.Group" in d:
        d = d[d["Protein.Group"].fillna("").astype(str) != ""]
    for run, g in d.groupby("Run"):
        g = g.groupby("Precursor.Id", as_index=False)["Precursor.Quantity"].max()
        tmp = paths.prec / (".%s.parquet" % run)
        g.to_parquet(tmp, index=False)
        os.replace(tmp, paths.prec / ("%s.parquet" % run))


def carryover(paths, rows, blank, top_n):
    """(carryover, number of reference samples, note) for blank row `blank`:
    of the precursors found in every sample acquired before the blank, the
    top_n by mean quantity over those samples; their summed quantity in the
    blank over their summed mean quantity."""
    import pandas as pd
    t = blank.get("acquired_at", "")
    refs = [r["run"] for r in rows.values()
            if r.get("kind") == "sample" and r.get("acquired_at") and t and r["acquired_at"] < t]
    if not refs:
        return None, 0, "no sample acquired before this blank"
    mats = []
    for run in refs:
        p = paths.prec / ("%s.parquet" % run)
        if not p.exists():
            continue
        mats.append(pd.read_parquet(p).set_index("Precursor.Id")["Precursor.Quantity"].rename(run))
    if not mats:
        return None, 0, "no precursor quantities for the earlier samples"
    m = pd.concat(mats, axis=1, join="inner")
    if m.empty:
        return None, len(mats), "no precursor is found in every earlier sample"
    top = m.mean(axis=1).nlargest(top_n)
    bp = paths.prec / ("%s.parquet" % blank["run"])
    b = pd.read_parquet(bp).set_index("Precursor.Id")["Precursor.Quantity"] if bp.exists() \
        else pd.Series(dtype=float)
    num = float(b.reindex(top.index).fillna(0).sum())
    return num / float(top.sum()), len(mats), ""


def evaluate(env, row):
    """Set row['status'] and row['failures'] from the thresholds in env."""
    if row.get("kind") not in ("standard", "blank"):
        row["status"], row["failures"] = "", ""
        return
    icol = env.get("QC_INTENSITY", "ms1_signal") or "ms1_signal"
    fails, checked = [], False
    for kind, key, col, way, label in CHECKS:
        if kind != row["kind"]:
            continue
        lim = _f(env.get(key, ""))
        if lim is None:
            continue
        v = _f(row.get(icol if col == "intensity" else col, ""))
        if v is None:
            continue
        checked = True
        if (way == "min" and v < lim) or (way == "max" and v > lim):
            name = INTENSITY.get(icol, icol) if col == "intensity" else label
            fails.append("%s %s %s %s" % (name, _fmt(v), "<" if way == "min" else ">", _fmt(lim)))
    row["failures"] = "; ".join(fails)
    row["status"] = "fail" if fails else ("pass" if checked else "na")


def _fmt(v):
    if v == int(v) and abs(v) < 1e7:
        return "{:,}".format(int(v))
    return "%.3g" % v


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------

def cmd_classify(env):
    std, blank = patterns(env)
    smap = stage_map(Paths(env["OUT_DIR"])) if env.get("OUT_DIR") else {}
    for line in sys.stdin:
        p = line.rstrip("\n")
        if p:
            print("%s\t%s" % (kind_of(smap.get(p, p), std, blank), p))


def _new_row(env, paths, run, path, smap, source):
    std, blank = patterns(env)
    real = smap.get(path, path)
    t, ts = acquired_at(real)
    return {"run": run, "kind": kind_of(real, std, blank), "path": real, "acquired_at": t,
            "time_source": ts, "processed_at": _iso(dt.datetime.now().astimezone()),
            "source": source}


def _carryover_rows(env, paths, rows, targets):
    """Fill carryover for blank rows in targets."""
    top_n = int(_f(env.get("QC_CARRYOVER_TOP_N", "")) or 100)
    for r in targets:
        if r.get("kind") != "blank":
            continue
        if not _deps():
            r["carryover"], r["carryover_refs"] = "", ""
            r["note"] = "carryover needs pandas and pyarrow"
            continue
        try:
            c, n, note = carryover(paths, rows, r, top_n)
        except Exception as e:  # never sink the pipeline for a metric
            c, n, note = None, 0, "carryover failed: %s" % e
        r["carryover"] = "" if c is None else "%.4g" % c
        r["carryover_refs"] = str(n)
        r["note"] = note


def _alert(env, paths, rows, r):
    """Write qc/alerts/<run>.json (details for the email) and return its path."""
    paths.alerts.mkdir(parents=True, exist_ok=True)
    icol = env.get("QC_INTENSITY", "ms1_signal") or "ms1_signal"
    metrics = ["precursors", "proteins", icol] + (["carryover"] if r["kind"] == "blank" else [])
    order = sorted(rows.values(), key=lambda x: x.get("acquired_at") or "~")
    t = r.get("acquired_at", "")
    same = [x for x in order if x["kind"] == r["kind"] and x["run"] != r["run"]
            and (x.get("acquired_at") or "") <= t][-5:]
    before = [x for x in order if x["kind"] == "sample" and (x.get("acquired_at") or "") < t][-1:]
    after = [x for x in order if x["kind"] == "sample" and (x.get("acquired_at") or "") > t][:1]
    pick = lambda x: {"run": x["run"], "acquired_at": x.get("acquired_at", ""),  # noqa: E731
                      "status": x.get("status", ""), **{m: x.get(m, "") for m in metrics}}
    d = {"run": r["run"], "kind": r["kind"], "path": r.get("path", ""),
         "acquired_at": t, "time_source": r.get("time_source", ""),
         "failures": r.get("failures", "").split("; "), "metrics": metrics,
         "values": pick(r), "previous": [pick(x) for x in same],
         "samples_around": [pick(x) for x in before + after], "note": r.get("note", "")}
    p = paths.alerts / ("%s.json" % r["run"])
    p.write_text(json.dumps(d, indent=1) + "\n")
    return p


def cmd_ingest(env, batch, report_dir, source="batch"):
    paths = Paths(env["OUT_DIR"])
    report_dir = Path(report_dir or paths.out / "runs")
    files = [l.strip() for l in Path(batch).read_text().splitlines() if l.strip()]
    stats = read_stats(report_dir / "report.stats.tsv")
    smap = stage_map(paths)
    rows = read_rows(paths)
    new = []
    for f in files:
        run = run_name(f)
        r = _new_row(env, paths, run, f, smap, source)
        s = stats.get(run)
        if s is None:
            r["note"] = "not in %s" % (report_dir / "report.stats.tsv")
        else:
            r.update({k: v for k, v in s.items() if k != "path"})
        rows[run] = r
        new.append(r)
    if _deps() and (report_dir / "report.parquet").exists():
        try:
            df = read_report(report_dir / "report.parquet", {r["run"] for r in new})
            save_precursors(paths, df, _f(env.get("QVALUE", "")) or 0.01)
        except Exception as e:
            print("qc_runs.py: WARNING: precursor quantities not saved: %s" % e, file=sys.stderr)
    _carryover_rows(env, paths, rows, new)
    report = []
    for r in new:
        evaluate(env, r)
        if r["kind"] in ("standard", "blank"):
            alert = _alert(env, paths, rows, r) if r["status"] == "fail" else ""
            report.append((r["status"], r["run"], r["kind"], r["failures"] or r.get("note", ""), alert))
    write_rows(paths, rows)
    write_status(paths, rows)
    # One line per QC run, for autodiann.sh: status, run, kind, failures, alert file.
    for line in report:
        print("\t".join(_clean(x) for x in line))


def _known_paths(paths):
    """{run name: pipeline path} from the processed-file lists."""
    out = {}
    for name in ("processed_files.txt", "qc_processed.txt", "final_files.txt"):
        try:
            for line in (paths.state / name).read_text().splitlines():
                if line.strip():
                    out.setdefault(run_name(line.strip()), line.strip())
        except OSError:
            pass
    return out


def cmd_backfill(env, report=None, force=False):
    """QC rows for runs in a finished (or interim) report: counts at 1% FDR
    per run from the report itself (the stats file of a final report counts
    match-between-runs identifications), signals from its stats file."""
    if not _deps():
        sys.exit("qc_runs.py backfill needs pandas and pyarrow")
    paths = Paths(env["OUT_DIR"])
    sources = []
    if report:
        sources.append((Path(report), "report"))
    else:
        for sub, label in (("final", "final"), ("interim", "interim"), ("qc/standards", "batch"),
                           ("runs", "batch")):
            p = paths.out / sub / "report.parquet"
            if p.exists():
                sources.append((p, label))
    if not sources:
        sys.exit("no report.parquet in final/, interim/ or runs/ of %s" % paths.out)
    q = _f(env.get("QVALUE", "")) or 0.01
    rows = read_rows(paths)
    smap = stage_map(paths)
    known = _known_paths(paths)
    done, touched = set(), []
    for rep, label in sources:
        stats = read_stats(rep.with_name(rep.name.replace(".parquet", ".stats.tsv")))
        df = read_report(rep)
        mbr = label == "final" and _final_has_mbr(rep)
        for run, g in df.groupby("Run"):
            if run in done or (run in rows and rows[run].get("source") == "batch" and not force):
                continue
            done.add(run)
            s = stats.get(run, {})
            path = s.get("path") or known.get(run, run)
            r = _new_row(env, paths, run, path, smap, label + (" (MBR)" if mbr else ""))
            r.update({k: v for k, v in s.items() if k != "path"})
            ok = g[g["Q.Value"] <= q]
            r["precursors"] = str(ok["Precursor.Id"].nunique())
            if "PG.Q.Value" in g:
                pg = g[(g["PG.Q.Value"] <= q) & (g["Protein.Group"].fillna("") != "")]
                r["proteins"] = str(pg["Protein.Group"].nunique())
            r["total_quantity"] = _num_str(ok["Precursor.Quantity"].sum())
            rows[run] = r
            touched.append(r)
        save_precursors(paths, df[df["Run"].isin([r["run"] for r in touched])], q)
    _carryover_rows(env, paths, rows, [r for r in rows.values() if r["kind"] == "blank"])
    for r in rows.values():
        evaluate(env, r)
    write_rows(paths, rows)
    write_status(paths, rows)
    print(json.dumps({"runs": len(touched), "total": len(rows),
                      "sources": [str(p) for p, _ in sources]}))


def _final_has_mbr(rep):
    log = rep.with_name("report.log.txt")
    try:
        return "--reanalyse" in log.read_text(errors="replace")[:20000]
    except OSError:
        return True


def cmd_summary(env):
    """Rows (status re-checked against the current thresholds), thresholds
    and patterns, as JSON for the UI."""
    paths = Paths(env["OUT_DIR"])
    rows = read_rows(paths)
    for r in rows.values():
        evaluate(env, r)
    std, blank = patterns(env)
    out = {"standards": std, "blanks": blank,
           "intensity": env.get("QC_INTENSITY", "ms1_signal") or "ms1_signal",
           "thresholds": {k: _f(env.get(k, "")) for _, k, _, _, _ in CHECKS},
           "carryover_top_n": int(_f(env.get("QC_CARRYOVER_TOP_N", "")) or 100),
           "rows": sorted(rows.values(), key=lambda r: r.get("acquired_at") or "~")}
    print(json.dumps(out))


def load_settings(env_path="", conf_path=""):
    """Settings from the run's env file (written by autodiann.sh), with the
    QC_* settings of its config file (autodiann.conf) on top when given: the
    UI passes the config so that thresholds edited since the job started, and
    runs started before QC existed, use the config as it is now."""
    env = load_env_file(env_path) if env_path and os.path.isfile(env_path) else {}
    if conf_path:
        from conf_schema import parse_assignments
        conf = parse_assignments(conf_path)
        for k, v in conf.items():
            if k.startswith("QC_") or (k in ("OUT_DIR", "QVALUE") and not env.get(k)):
                env[k] = v
    if env.get("OUT_DIR"):
        env["OUT_DIR"] = os.path.expanduser(env["OUT_DIR"])
    if not env.get("OUT_DIR"):
        sys.exit("qc_runs.py: OUT_DIR is not set (give --env or --conf)")
    return env


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("classify", "ingest", "backfill", "summary"):
        p = sub.add_parser(name)
        p.add_argument("--env", default="", help="the run's .autodiann_state/diann_env.sh")
        p.add_argument("--conf", default="", help="the run's autodiann.conf (QC settings win over --env)")
        if name == "ingest":
            p.add_argument("--batch", required=True)
            p.add_argument("--report-dir", default="")
        if name == "backfill":
            p.add_argument("--report", default="")
            p.add_argument("--force", action="store_true", help="also redo runs recorded live")
    p = sub.add_parser("acquired")
    p.add_argument("raw", nargs="+")
    a = ap.parse_args(argv)
    if a.cmd == "acquired":
        for r in a.raw:
            print("%s\t%s\t%s" % (r, *acquired_at(r)))
        return
    env = load_settings(a.env, a.conf)
    if a.cmd == "classify":
        cmd_classify(env)
    elif a.cmd == "ingest":
        cmd_ingest(env, a.batch, a.report_dir)
    elif a.cmd == "backfill":
        cmd_backfill(env, a.report or None, a.force)
    else:
        cmd_summary(env)


if __name__ == "__main__":
    main()
