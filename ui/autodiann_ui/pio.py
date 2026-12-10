"""proteomeio analyses: config, Slurm job, remote ops.

An analysis is a folder on the cluster holding proteomeio's analysis config
(analysis.json: a tree of steps), the UI's own settings (proteomeio_ui.json:
name, Slurm resources) and the outputs of its nodes (nodes/<step>/<key>/).
The steps and their parameters come from the cluster's proteomeio
(options.py describe), so the browser always matches the code that runs. All
computation runs in Slurm jobs (job_script: process.py run, for every node
that is not current or a chosen subset); the login node only writes the
config, validates it with options.py (standard library only), submits the job
and reads node status.

A local analysis (PioRemote with local=True, over ssh.LocalShell) is the same
folder on this computer: the same job script runs as a background process
(its PID stands in for the Slurm job ID), on a copy of the report fetched
from the cluster into input/ (local_report) with its mtime kept, so a changed
report makes the nodes stale as it does on the cluster.
"""

import base64
import json
import os
import re
import subprocess
from shlex import quote

from .remote import SEP, _json_or, _text, raise_remote, resolve_env
from .ssh import RemoteError

DEFAULT_RESOURCES = {"partition": "research", "cpus": "8", "mem": "64G", "time": "12:00:00"}
CONFIG_FILE = "analysis.json"
UI_FILE = "proteomeio_ui.json"


def _safe(text):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("_") or "analysis"


def slurm_resources(given, defaults=DEFAULT_RESOURCES):
    """defaults updated with given, each value checked (they go into #SBATCH lines)."""
    r = dict(defaults, **{k: str(v).strip() for k, v in (given or {}).items() if str(v).strip()})
    for k, pat in (("cpus", r"\d+"), ("mem", r"\d+[KMGTkmgt]?"),
                   ("time", r"(\d+-)?\d+(:\d+){0,2}"), ("partition", r"[A-Za-z0-9_.,-]+")):
        if not re.fullmatch(pat, str(r[k])):
            raise ValueError(f"Invalid Slurm {k}: {r[k]!r}")
    return r


_NODE_ID = re.compile(r"[a-z0-9_]{1,32}")


def run_args(run):
    """process.py run options for {nodes: [...], stages: [step ids], through:
    node, force: bool, adapt: bool}: the listed nodes (with anything they
    read that is not current), what is not current through one node, or
    every node that is not current."""
    run = run or {}
    nodes = [s for s in (run.get("nodes") or []) if s]
    stages = [s for s in (run.get("stages") or []) if s]
    through = run.get("through") or ""
    for s in nodes + stages + ([through] if through else []):
        if not _NODE_ID.fullmatch(s):
            raise ValueError(f"Invalid node or step name {s!r}")
    args = []
    if nodes:
        args += ["--nodes", ",".join(nodes)]
    if stages:
        args += ["--stages", ",".join(stages)]
    if through and not nodes and not stages:
        args += ["--through", through]
    if run.get("force"):
        args.append("--force")
    if run.get("adapt"):
        args.append("--adapt")
    return args


# Which raw files of an autodiann interim report a live analysis's job is
# analysing / last analysed successfully (job_script).
INPUTS_RUNNING = ".inputs_running.txt"
INPUTS_DONE = ".inputs_done.txt"


def inputs_list(report):
    """autodiann's list of the raw files in report, when it is a run's interim
    report (else "")."""
    r = (report or "").rstrip("/")
    if not r.endswith("/interim/report.parquet"):
        return ""
    return r[:-len("/interim/report.parquet")] + "/.autodiann_state/interim_report_files.txt"


def job_script(spec):
    """Slurm batch script running process.py run in the conda env.

    spec: name, out_dir, proteomeio_dir, env_path, args (process.py run
    options), resources, and optionally inputs (autodiann's list of the raw
    files in the report, see inputs_list). The job keeps OUT/.pio_status.json
    current (queued/running/done/failed/terminated), like autodiann's
    status.json, and with inputs copies the list to OUT/INPUTS_RUNNING when it
    starts and to OUT/INPUTS_DONE when it succeeds (for the run's per-file
    status).
    """
    r = slurm_resources(spec.get("resources"))
    out = spec["out_dir"].rstrip("/")
    inputs = ""
    if spec.get("inputs"):
        inputs = (f'cp -f {quote(spec["inputs"])} "$OUT/{INPUTS_RUNNING}.tmp" 2>/dev/null '
                  f'&& mv -f "$OUT/{INPUTS_RUNNING}.tmp" "$OUT/{INPUTS_RUNNING}"\n')
    cmd = " ".join(quote(a) for a in [
        f"{spec['proteomeio_dir'].rstrip('/')}/process.py", "run", out, *spec.get("args", [])])
    return f"""#!/bin/bash
#SBATCH --job-name=pio-{_safe(spec['name'])[:40]}
#SBATCH --partition={r['partition']}
#SBATCH --cpus-per-task={r['cpus']}
#SBATCH --mem={r['mem']}
#SBATCH --time={r['time']}
#SBATCH --output={out}/proteomeio_%j.log
# Written by autodiann-ui. Runs proteomeio's stages for one analysis.

OUT={quote(out)}
ENV={quote(spec['env_path'])}

pio_status() {{
    printf '{{"state": "%s", "job_id": "%s", "exit_code": %s, "updated_at": "%s"}}\\n' \\
        "$1" "${{SLURM_JOB_ID:-}}" "$2" "$(date '+%Y-%m-%dT%H:%M:%S%z')" \\
        > "$OUT/.pio_status.json.tmp" && mv -f "$OUT/.pio_status.json.tmp" "$OUT/.pio_status.json"
}}
pio_exit() {{
    local rc=$?
    if [ -f "$OUT/{INPUTS_RUNNING}" ]; then
        if [ "$rc" -eq 0 ]; then mv -f "$OUT/{INPUTS_RUNNING}" "$OUT/{INPUTS_DONE}"
        else rm -f "$OUT/{INPUTS_RUNNING}"; fi
    fi
    if [ "$rc" -eq 0 ]; then pio_status done 0
    elif [ "$rc" -ge 128 ]; then pio_status terminated "$rc"
    else pio_status failed "$rc"; fi
}}
trap pio_exit EXIT
trap 'exit 143' TERM
pio_status running null
{inputs}
# Use the env's python and R; activate it when conda is available so R's
# environment variables (R_HOME etc.) are set too.
export PATH="$ENV/bin:$PATH"
if command -v conda >/dev/null 2>&1; then
    eval "$(conda shell.bash hook 2>/dev/null)" && conda activate "$ENV" 2>/dev/null || true
    export PATH="$ENV/bin:$PATH"  # in case activation failed but the hook activated base
fi
RSCRIPT=$(command -v Rscript || true)
if [ -z "$RSCRIPT" ]; then
    echo "ERROR: Rscript not found in $ENV (install R and limpa into the env)." >&2
    exit 2
fi
echo "proteomeio job $SLURM_JOB_ID on $(hostname): python $(command -v python), Rscript $RSCRIPT"

cd "$OUT"
python -u {cmd} --rscript "$RSCRIPT"
"""


# Shell: rewrite the report of every read node of $OUT/analysis.json to $R,
# and set the final analysis's parameters ($P, as JSON) the live one changes.
_SET_REPORT = r'''python3 - "$OUT/analysis.json" "$R" "$P" <<'PYEOF' || { echo "could not set the report in $OUT/analysis.json"; exit 1; }
import json, sys
path, report, by_step = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])
cfg = json.load(open(path))
for n in cfg.get("nodes", {}).values():
    if n.get("step") == "read":
        n.setdefault("params", {})["report"] = report
    if n.get("step") in by_step:
        n.setdefault("params", {}).update(by_step[n["step"]])
tmp = path + ".tmp"
with open(tmp, "w") as f:
    json.dump(cfg, f, indent=2)
    f.write("\n")
__import__("os").replace(tmp, path)
PYEOF'''

# Shell: exit 0 (nothing to do) while the job in $OUT/.pio_status.json is queued.
_SKIP_IF_QUEUED = r'''j=$(grep -o '"job_id": *"[0-9]*"' "$OUT/.pio_status.json" 2>/dev/null | grep -o '[0-9][0-9]*')
if [ -n "$j" ] && [ -n "$(squeue -h -j "$j" -o %i 2>/dev/null)" ]; then
    echo "proteomeio job $j is still running for $OUT; this update is skipped"; exit 0
fi'''


def follow_up_script(out_dir, report, live=False, finalise=False):
    """autodiann follow-up submitting the analysis job already written to
    out_dir (its config has no samples table, so every run goes forward with
    one batch and no conditions).

    on_done (live=False): once the run has finished. With finalise (an
    analysis that followed the interim report while the run went), its
    analysis.json, with whatever the reviewer changed meanwhile, is pointed
    at report (the final one) with FINAL_PARAMS (undoing LIVE_PARAMS), and
    an interim update job still queued or running is stopped first.
    on_interim (live=True): after every interim report; does nothing while
    the previous update's job is still queued or running, or once the
    analysis reads the final report."""
    out = out_dir.rstrip("/")
    pre = ""
    if live:
        pre = _SKIP_IF_QUEUED + '''
grep -q '/interim/report\\.parquet' "$OUT/analysis.json" 2>/dev/null \\
    || { echo "$OUT no longer reads the interim report; update skipped"; exit 0; }'''
    elif finalise:
        pre = f'''
P={quote(json.dumps(FINAL_PARAMS))}
{_SET_REPORT}
echo "analysis switched to the final report $R"
{_ALIVE_SLURM}
{_JOB_OF}
dep=""; j=$(job_of "$OUT")
if job_alive "$j"; then
    scancel "$j" 2>/dev/null
    for _ in $(seq 1 90); do job_alive "$j" || break; sleep 1; done
    if job_alive "$j"; then dep="--dependency=afterany:$j"; echo "interim update job $j still stopping; queued after it"
    else echo "stopped interim update job $j"; fi
fi'''
    what = "after each interim report of the running" if live else "for the finished"
    return f"""#!/bin/bash
# Written by autodiann-ui: queue the proteomeio analysis in {out}
# {what} autodiann run.
OUT={quote(out)}; R={quote(report)}
[ -f "$R" ] || {{ echo "no report at $R; analysis not queued"; exit 1; }}
{pre}
cd "$OUT" || exit 1
id=$(command sbatch --parsable ${{dep:-}} proteomeio_job.sh 2>&1) || {{ echo "sbatch failed: $id"; exit 1; }}
id=${{id%%;*}}
printf '{{"state": "queued", "job_id": "%s", "exit_code": null, "updated_at": "%s"}}\\n' \\
    "$id" "$(date '+%Y-%m-%dT%H:%M:%S%z')" > "$OUT/.pio_status.json"
echo "queued proteomeio job $id"
"""


# -- runs and the folders their raw files came from -------------------------------

def _run_name(path):
    """DIA-NN's run name for a raw file autodiann processed: its basename
    without the extension (.raw, .d, .mzML)."""
    base = path.rstrip("/").rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[0] if "." in base else base


def run_folders(paths, stagemap_lines=()):
    """({run: folder}, {run: label}) for the raw files autodiann processed
    (paths, as in processed_files.txt): the folder directly holding each
    file, after a staged copy (a basename shared across raw folders) is
    mapped back to its source through staged_map.tsv lines (staged<TAB>
    source). A label is the folder's name, with as many parent folders in
    front as it takes to tell apart folders of the same name."""
    stagemap = {}
    for line in stagemap_lines:
        staged, _, src = line.rstrip("\n").partition("\t")
        if staged and src:
            stagemap[staged] = src
    folders = {}
    for p in paths:
        p = p.strip()
        if not p:
            continue
        src = stagemap.get(p, p).rstrip("/")
        folders[_run_name(p)] = src.rsplit("/", 1)[0] if "/" in src else ""
    dirs = sorted(set(folders.values()))
    parts = {d: [x for x in d.split("/") if x] or [d] for d in dirs}
    labels_of, depth = {}, 1
    while True:
        labels_of = {d: "/".join(parts[d][-depth:]) for d in dirs}
        if len(set(labels_of.values())) == len(dirs) or all(depth >= len(v) for v in parts.values()):
            break
        depth += 1
    return folders, {r: labels_of[d] for r, d in folders.items()}


# -- local analyses -------------------------------------------------------------------

LOCAL_INPUT = "input"


def local_report(out_dir):
    """Where a local analysis keeps its copy of the cluster's report."""
    return f"{out_dir.rstrip('/')}/{LOCAL_INPUT}/report.parquet"


# The Read report step's labels for its reports, as proteomeio's
# options.source_label / report_sources give them (proteomeio is on the
# cluster, so not importable here): keep the two in step.
_GENERIC_DIRS = {"final", "interim", "diann-result", "diann_result", "diann", "report",
                 "reports", "result", "results", "out", "output", "input", ""}


def source_label(path):
    parts = str(path).replace("\\", "/").rstrip("/").split("/")
    stem = re.sub(r"\.(parquet|tsv|csv|txt)$", "", parts[-1], flags=re.I) if parts else ""
    if stem and stem.lower() not in _GENERIC_DIRS and not stem.lower().startswith("report"):
        return stem
    for d in reversed(parts[:-1]):
        if d.lower() not in _GENERIC_DIRS:
            return d
    return stem or "report"


def report_sources(params):
    """[(label, path)] of a read node's params: its report, then its further
    reports. Raises ValueError on a repeated or invalid label."""
    more = params.get("more_reports") or []
    if isinstance(more, str):
        more = more.splitlines()
    given = [((params.get("report_label") or "").strip(), (params.get("report") or "").strip())]
    for line in more:
        line = str(line).strip()
        if not line:
            continue
        lab, sep, path = line.partition("=")
        if not sep or lab.strip().startswith("/"):
            lab, path = "", line
        given.append((lab.strip(), path.strip()))
    out, seen = [], set()
    for lab, path in given:
        if lab and lab in seen:
            raise ValueError(f"two reports are labelled {lab!r}")
        if not lab:
            base = lab = source_label(path)
            i = 2
            while lab in seen:
                lab, i = f"{base}-{i}", i + 1
        if "/" in lab or ":" in lab:
            raise ValueError(f"report label {lab!r}: no '/' or ':' in a label")
        seen.add(lab)
        out.append((lab, path))
    return out


def read_params(config):
    """The read node's params of a (version-2) config ({} if none)."""
    root = next((n for n in (config.get("nodes") or {}).values() if n.get("step") == "read"), {})
    return root.get("params") or {}


def local_more_report(out_dir, label):
    """Where a local analysis keeps its copy of a further report."""
    return f"{out_dir.rstrip('/')}/{LOCAL_INPUT}/more/{label}.parquet"


def with_report(config, report, out_dir=None):
    """A copy of config with every read node reading report. With out_dir (a
    local analysis), further reports read their copies there, each keeping
    its label."""
    cfg = json.loads(json.dumps(config))
    for n in (cfg.get("nodes") or {}).values():
        if n.get("step") == "read":
            p = n.setdefault("params", {})
            if out_dir and p.get("more_reports"):
                srcs = report_sources(p)
                p["report_label"] = srcs[0][0]
                p["more_reports"] = [f"{lab} = {local_more_report(out_dir, lab)}"
                                     for lab, _ in srcs[1:]]
            p["report"] = report
    return cfg


def read_local_status(out_dir):
    """A local analysis's .pio_status.json ({} when missing or unreadable)."""
    try:
        with open(os.path.join(out_dir, ".pio_status.json")) as f:
            st = json.load(f)
        return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


def write_local_status(out_dir, state, note="", job_id=""):
    """Set a local analysis's .pio_status.json (written by this UI while it
    copies the report, before the job takes over)."""
    path = os.path.join(out_dir, ".pio_status.json")
    os.makedirs(out_dir, exist_ok=True)
    with open(path + ".tmp", "w") as f:
        json.dump({"state": state, "job_id": job_id, "exit_code": None,
                   "updated_at": "", "note": note}, f)
        f.write("\n")
    os.replace(path + ".tmp", path)


def local_job_alive(job_id):
    """Whether the local job with this PID is still running (and is one)."""
    if not re.fullmatch(r"\d+", str(job_id or "")):
        return False
    try:
        r = subprocess.run(["ps", "-o", "command=", "-p", str(job_id)],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return "proteomeio_job" in r.stdout


def local_job_state(out_dir):
    """(state, running) of a local analysis's job from its status file and
    the process table (runfiles.analysis_job's local counterpart)."""
    try:
        with open(os.path.join(out_dir, ".pio_status.json")) as f:
            st = json.load(f)
    except (OSError, ValueError):
        return "", False
    state = st.get("state") or ""
    if state in ("queued", "running"):
        if local_job_alive(st.get("job_id")):
            return "running", True
        return ("queued", False) if not st.get("job_id") else ("lost", False)
    return state, False


# Shell: job_alive JOB succeeds while the job is queued or running.
_ALIVE_SLURM = 'job_alive() { [ -n "$1" ] && [ -n "$(squeue -h -j "$1" -o %i 2>/dev/null)" ]; }'
_ALIVE_LOCAL = ('job_alive() { [ -n "$1" ] && ps -o command= -p "$1" 2>/dev/null '
                '| grep -q proteomeio_job; }')
_JOB_OF = r'''job_of() { grep -o '"job_id": *"[0-9]*"' "$1/.pio_status.json" 2>/dev/null | grep -o '[0-9][0-9]*'; }'''
_QUEUED = r'''printf '{"state": "queued", "job_id": "%s", "exit_code": null, "updated_at": "%s"}\n' \
    "$id" "$(date '+%Y-%m-%dT%H:%M:%S%z')" > "$OUT/.pio_status.json"'''
# Shell: start $OUT/proteomeio_job.sh; sets $id (or prints #error and exits).
_LAUNCH_SLURM = r'''cd "$OUT" && id=$(command sbatch --parsable proteomeio_job.sh 2>&1) || { echo "#error $id"; exit 0; }
id=${id%%;*}
''' + _QUEUED
# Locally: a background process in a process group of its own (set -m), so
# cancelling stops proteomeio's python and R too; its PID is the job ID
# (SLURM_JOB_ID in the job, so the status file names it). caffeinate keeps a
# Mac from sleeping while it runs. Marked queued first: the job overwrites
# that with running as soon as it starts.
_LAUNCH_LOCAL = r'''cd "$OUT" || { echo "#error cannot open $OUT"; exit 0; }
id=""
''' + _QUEUED + r'''
C=""; command -v caffeinate >/dev/null 2>&1 && C="caffeinate -i"
set -m
nohup bash -c 'export SLURM_JOB_ID=$$; exec '"$C"' bash proteomeio_job.sh' \
    > "$OUT/proteomeio_start.log" 2>&1 < /dev/null &
id=$!
set +m
mv -f "$OUT/proteomeio_start.log" "$OUT/proteomeio_$id.log"'''


def default_config(spec, report="", samples=None, multiplexed=False):
    """The default workflow (the spec's template) for a report."""
    cfg = json.loads(json.dumps(spec["templates"]["multiplexed" if multiplexed else "labelfree"]))
    for n in cfg["nodes"].values():
        if n["step"] == "read":
            n["params"]["report"] = report
        if n["step"] == "samples" and samples is not None:
            n["params"]["samples"] = samples
    return cfg


# proteomeio organism -> (NCBI taxon, UniProt species mnemonic, scientific name,
# file-name words incl. the UniProt reference proteome).
_ORGANISMS = {
    "hsapiens": ("9606", "HUMAN", "homo sapiens", {"human", "hsapiens", "homo", "up000005640"}),
    "mmusculus": ("10090", "MOUSE", "mus musculus", {"mouse", "mmusculus", "musculus", "up000000589"}),
    "rnorvegicus": ("10116", "RAT", "rattus norvegicus", {"rat", "rnorvegicus", "rattus", "up000002494"}),
    "drerio": ("7955", "DANRE", "danio rerio", {"zebrafish", "drerio", "danio", "up000000437"}),
    "dmelanogaster": ("7227", "DROME", "drosophila melanogaster",
                      {"drosophila", "dmelanogaster", "melanogaster", "fly", "up000000803"}),
    "celegans": ("6239", "CAEEL", "caenorhabditis elegans",
                 {"celegans", "elegans", "caenorhabditis", "worm", "up000001940"}),
}


def guess_organism(fasta, headers=""):
    """The proteomeio organism of a FASTA, from its first headers (UniProt
    OX= / OS= / ID_SPECIES) or else its file name; "" if not recognised."""
    votes = {}
    for line in headers.splitlines():
        if not line.startswith(">"):
            continue
        ox = re.search(r"\bOX=(\d+)", line)
        os_ = re.search(r"\bOS=(.+?)(?:\s+[A-Z]{2}=|$)", line)
        mn = re.search(r"^>\S*?_([A-Z0-9]{3,5})\b", line)
        for org, (tax, mnem, sci, _) in _ORGANISMS.items():
            if (ox and ox.group(1) == tax) or (mn and mn.group(1) == mnem) \
                    or (os_ and os_.group(1).lower().startswith(sci)):
                votes[org] = votes.get(org, 0) + 1
                break
    if votes:
        return max(votes, key=lambda k: votes[k])
    name = (fasta or "").rsplit("/", 1)[-1].lower()
    words = set(re.split(r"[^a-z0-9]+", name))
    joined = re.sub(r"[^a-z]+", " ", name)
    for org, (_, _, sci, keys) in _ORGANISMS.items():
        if words & keys or sci in joined:
            return org
    return ""


def with_organism(config, organism):
    """config with the enrichment steps set to organism (unchanged if "")."""
    if organism:
        for n in (config.get("nodes") or {}).values():
            if n.get("step") == "enrich":
                n.setdefault("params", {})["go_organism"] = organism
    return config


# Parameters a live analysis sets differently from proteomeio's defaults, for
# speed: it reruns after every interim report. GO term simplification
# (clusterProfiler::simplify) can take most of an hour on a large DE list.
# The final analysis, which takes over the live tree, sets them back.
LIVE_PARAMS = {"enrich": {"simplify": False}}
FINAL_PARAMS = {"enrich": {"simplify": True}}


def with_params(config, by_step):
    """config with the parameters in by_step ({step: {key: value}}) set on
    every node of those steps."""
    for n in (config.get("nodes") or {}).values():
        if n.get("step") in by_step:
            n.setdefault("params", {}).update(by_step[n["step"]])
    return config


def is_v1(config):
    return bool(config) and "nodes" not in config


def config_from_legacy(old):
    """A version-1 config (convert it with PioRemote.migrate) for analysis
    settings saved by the module-based UI (modules / values / samples)."""
    stage_of = {
        "load": ["contam_keywords", "remove_contaminants", "contam_tag", "qval", "lib_pg_qval",
                 "id_qval", "channels", "sum_channels", "normalize_channel", "channel_qval"],
        "qc": ["min_proteins_per_run", "run_cut", "run_cut_metric", "run_cut_by",
               "run_cut_threshold", "drop_duplicates", "force_keep", "force_drop"],
        "features": ["feature_cut_mode", "feature_cut_n", "smooth_sigma"],
        "dea": ["dea_scheme", "reference_condition", "missingness_covariate", "covariates_csv",
                "channel_contrasts"],
        "explore": ["plots", "mds_top", "volcano_xlim", "volcano_ylim"],
        "go": ["go_method", "go_organism", "go_ontology", "pval_thresh", "fc_min", "fc_max"],
        "rna": ["rna_path"],
        "turnover": ["turnover_new", "turnover_old", "doubling_time", "turnover_use_imputed",
                     "pval_thresh", "min_points", "min_times"],
    }
    lists = {"contam_keywords", "channels", "sum_channels", "force_keep", "force_drop",
             "channel_contrasts", "plots", "turnover_new", "turnover_old"}
    stages = {"load": {"report": old.get("report") or ""}}
    for k, v in (old.get("values") or {}).items():
        if k == "contam_keywords" and not str(v or "").strip():
            continue  # blank meant proteomeio's default list
        if k in lists and isinstance(v, str):
            v = v.replace(",", " ").split()
        for sid, keys in stage_of.items():
            if k in keys:
                stages.setdefault(sid, {})[k] = v
    mods = old.get("modules") or {}
    if mods.get("contaminants") is False:
        stages["load"]["remove_contaminants"] = False
    if mods.get("feature_cut") is False:
        stages.setdefault("features", {})["feature_cut_mode"] = "none"
    samples = old.get("samples") or []
    if samples:
        stages.setdefault("qc", {})["samples"] = [
            {"run": x["run"], "include": x.get("include", True),
             "batch": x.get("batch") or "all", "condition": x.get("condition") or "unknown",
             "time": x.get("time") or None} for x in samples]
    enabled = {k: bool(mods[k]) for k in ("go", "rna", "turnover") if k in mods}
    return {"version": 1, "stages": stages, "enabled": enabled}


def report_of(config):
    """The report path of a config (either version)."""
    if not config:
        return ""
    if is_v1(config):
        return ((config.get("stages") or {}).get("load") or {}).get("report", "")
    root = next((n for n in (config.get("nodes") or {}).values() if n.get("step") == "read"), {})
    return (root.get("params") or {}).get("report", "")


def _write_files(files, on_error, folder="$OUT"):
    """Shell writing {name: text} into folder (base64, so any content is safe)."""
    return "\n".join(
        f"printf %s {quote(base64.b64encode(v.encode()).decode())} | base64 -d > "
        f"\"{folder}/{k}\" || {{ {on_error.format(name=k)}; }}" for k, v in files.items())


class PioRemote:
    """Cluster-side operations for proteomeio analyses (over a Remote)."""

    R_PACKAGES = ["limpa", "arrow", "clusterProfiler"]  # arrow: limpa::readDIANN reads parquet
    ORGDB = {"hsapiens": "org.Hs.eg.db", "mmusculus": "org.Mm.eg.db",
             "rnorvegicus": "org.Rn.eg.db", "drerio": "org.Dr.eg.db",
             "dmelanogaster": "org.Dm.eg.db", "celegans": "org.Ce.eg.db"}

    def __init__(self, remote, proteomeio_dir, env, local=False):
        self.remote = remote
        self.pio_dir = proteomeio_dir
        self.env = env
        self.local = local  # jobs run here as background processes, not Slurm jobs
        self._alive = (_ALIVE_LOCAL if local else _ALIVE_SLURM) + "\n" + _JOB_OF + "\n"

    def _resolve(self):
        # Shell snippet: $PIO and $ENV as absolute paths ("" if not found), and
        # $PY, a python for options.py (standard library only).
        return f'''
p={quote(self.pio_dir)}; case "$p" in "~"*) p="$HOME${{p#\\~}}";; esac; PIO=$p
''' + resolve_env(self.env) + '''
PY="$ENV/bin/python"; [ -x "$PY" ] || PY=$(command -v python3 || echo python3)
'''

    def check(self):
        """Environment check by file presence only (nothing is executed)."""
        pk = " ".join(self.R_PACKAGES + sorted(set(self.ORGDB.values())))
        _, out, _ = self.remote._run(self._resolve() + f'''
echo "$PIO"; echo "$ENV"
[ -f "$PIO/process.py" ] && echo y || echo n
[ -x "$ENV/bin/python" ] && echo y || echo n
[ -x "$ENV/bin/Rscript" ] && echo y || echo n
ls -d "$ENV"/lib/python3*/site-packages/pyarrow >/dev/null 2>&1 && echo y || echo n
for p in {pk}; do [ -d "$ENV/lib/R/library/$p" ] && echo "$p"; done | tr '\\n' ' '; echo
[ -f "$PIO/options.py" ] && echo y || echo n
''')
        lines = (_text(out).splitlines() + [""] * 8)[:8]
        pio, env, has_pio, has_py, has_r, has_arrow, rpk, has_opts = lines
        rpk = set(rpk.split())
        problems = []
        if has_pio != "y":
            problems.append(f"process.py not found in {pio or self.pio_dir}")
        elif has_opts != "y":
            problems.append(f"proteomeio in {pio} predates staged analyses (no options.py); "
                            "update it")
        if not env:
            problems.append(f"conda env {self.env!r} not found")
        else:
            if has_py != "y":
                problems.append(f"no python in {env}")
            if has_arrow != "y":
                problems.append("pyarrow is not installed in the env (needed to read "
                                "report.parquet)")
            if has_r != "y":
                problems.append("R (Rscript) is not installed in the env")
            missing = [p for p in self.R_PACKAGES if p not in rpk]
            if has_r == "y" and missing:
                problems.append("R packages missing: " + ", ".join(missing))
        return {"proteomeio_dir": pio, "env_path": env, "problems": problems,
                "orgdbs": sorted(k for k, v in self.ORGDB.items() if v in rpk)}

    def spec(self):
        """The stage spec of the cluster's proteomeio (options.py describe)."""
        _, out, err = self.remote._run(self._resolve() + '''
[ -f "$PIO/options.py" ] || { echo "#error no options.py in $PIO (proteomeio predates staged analyses; update it)"; exit 0; }
"$PY" "$PIO/options.py" describe 2>&1
''')
        text = _text(out).strip()
        if text.startswith("#error"):
            raise RemoteError(text[7:])
        data = _json_or(text.splitlines()[-1] if text else "")
        if not data:
            raise_remote("could not read the proteomeio stage spec", out, err)
        return data

    def runs_of(self, report, more=(), combine="merge"):
        """Runs of several reports read together (the Read step's further
        reports): more is [(label, path)] after report's own (label, path).
        Merge: runs matched by name; distinct: label/run. "sources" maps
        each run to the labels of the reports it is in."""
        srcs = [tuple(x) for x in more]
        args = " ".join(f"{quote(lab)} {quote(path)}" for lab, path in srcs)
        _, out, err = self.remote._run(self._resolve() + f'''
"$ENV/bin/python" - {quote(combine)} {args} <<'PYEOF' 2>&1 || echo "#fail"
import json, os, sys
import pyarrow.parquet as pq
combine, rest = sys.argv[1], sys.argv[2:]
runs, chans, missing = {{}}, set(), []
for lab, path in zip(rest[0::2], rest[1::2]):
    if not os.path.isfile(path):
        missing.append(path)
        continue
    f = pq.ParquetFile(path)
    cols = [c for c in ("Run", "Channel") if c in f.schema_arrow.names]
    t = f.read(columns=cols)
    for r in set(t.column("Run").to_pylist()):
        name = r if combine == "merge" else f"{{lab}}/{{r}}"
        runs.setdefault(name, []).append(lab)
    if "Channel" in cols:
        chans |= {{c for c in t.column("Channel").to_pylist() if c}}
print(json.dumps({{"runs": sorted(runs), "channels": sorted(chans), "source": "report",
                  "sources": {{r: ",".join(v) for r, v in runs.items()}},
                  "missing_reports": missing}}))
PYEOF
''', timeout=180)
        text = _text(out).strip()
        data = _json_or(text.splitlines()[-1] if text else "")
        if not data:
            raise_remote("could not read the runs of the reports", out, err)
        if data["missing_reports"] and len(data["missing_reports"]) == len(srcs):
            data["missing"] = True
        return data

    def runs(self, report, fallback_list="", stagemap=""):
        """Runs (and channels) in a report: reads only the Run/Channel columns.

        Falls back to the run list autodiann processed (file basenames) when
        the env cannot read parquet yet. With autodiann's processed list and
        stagemap (staged_map.tsv), also the folder each run's raw file came
        from (run_folders): "folders" and "folder_labels".
        """
        _, out, err = self.remote._run(self._resolve() + f'''
if [ ! -f {quote(report)} ]; then echo "#missing"
else "$ENV/bin/python" - {quote(report)} <<'PYEOF' 2>&1 || echo "#fail"
import json, sys
import pyarrow.parquet as pq
f = pq.ParquetFile(sys.argv[1])
names = f.schema_arrow.names
cols = [c for c in ("Run", "Channel") if c in names]
t = f.read(columns=cols)
runs = sorted(set(t.column("Run").to_pylist()))
chans = sorted({{c for c in t.column("Channel").to_pylist() if c}}) if "Channel" in cols else []
print(json.dumps({{"runs": runs, "channels": chans, "source": "report"}}))
PYEOF
fi
echo {SEP}
f={quote(fallback_list)}
[ -n "$f" ] && [ -f "$f" ] && cat "$f"
echo {SEP}
m={quote(stagemap)}
[ -n "$m" ] && [ -f "$m" ] && cat "$m"
''', timeout=120)
        first, _, rest = _text(out).partition(SEP + "\n")
        fb, _, sm = rest.partition(SEP + "\n")
        paths = [x for x in fb.splitlines() if x.strip()]
        runs = sorted({_run_name(x) for x in paths})
        folders, labels = run_folders(paths, sm.splitlines())
        res = self._runs(first, runs, report, err)
        res.update(folders=folders, folder_labels=labels)
        return res

    @staticmethod
    def _runs(first, runs, report, err):
        if first.strip() == "#missing":
            # Not an error: a live run's interim report appears only once
            # enough runs are processed.
            return {"runs": runs, "channels": [], "source": "autodiann" if runs else "none",
                    "missing": True}
        data = _json_or(first.strip().splitlines()[-1] if first.strip() else "")
        if data:
            return data
        reason = first.strip().splitlines()[-2] if len(first.strip().splitlines()) > 1 else first.strip()
        if runs:
            return {"runs": runs, "channels": [], "source": "autodiann",
                    "note": "Run names from autodiann's processed-file list; the report "
                            f"could not be read ({reason[-200:]})."}
        raise RemoteError(f"could not read runs from {report}: {reason[-300:] or err[-300:]}")

    def rna_columns(self, path):
        """Sample columns of an RNA table (CSV / TSV, optionally gzipped): the
        numeric columns after the first, judged on the first 200 rows; reads
        nothing else (standard library only)."""
        _, out, err = self.remote._run(self._resolve() + f'''
"$PY" - {quote(path)} <<'PYEOF' 2>&1 || echo "#fail"
import csv, gzip, json, re, sys
p = sys.argv[1]
sep = "\\t" if re.search(r"\\.(tsv|txt|tab)(\\.gz)?$", p, re.I) else ","
with (gzip.open if p.endswith(".gz") else open)(p, "rt", newline="") as fh:
    r = csv.reader(fh, delimiter=sep)
    head = next(r)
    rows = [row for _, row in zip(range(200), r)]
def numeric(i):
    n = 0
    for row in rows:
        v = row[i].strip() if i < len(row) else ""
        if v in ("", "NA", "nan", "NaN"):
            continue
        try:
            float(v)
        except ValueError:
            return False
        n += 1
    return n > 0
cols = [h for i, h in enumerate(head) if i > 0 and numeric(i)]
print(json.dumps({{"samples": cols, "other_columns": [h for h in head if h not in cols]}}))
PYEOF
''', timeout=120)
        text = _text(out).strip()
        data = _json_or(text.splitlines()[-1] if text else "")
        if not data:
            raise RemoteError(f"could not read the columns of {path}: "
                              f"{(text or _text(err)).strip()[-300:]}")
        return data

    def load(self, out_dir):
        """{ui, config} saved in an analysis folder (either may be None)."""
        o = out_dir.rstrip("/")
        ui = self.remote.read_file(f"{o}/{UI_FILE}")
        cfg = self.remote.read_file(f"{o}/{CONFIG_FILE}")
        return {"ui": _json_or(ui) if ui else None, "config": _json_or(cfg) if cfg else None}

    def _write_and_check(self, out, files, then="", before="", timeout=60):
        """Run the shell in before (it may refuse with "#error ..."; exit 0),
        validate analysis.json with options.py, and only then write files to
        OUT and run the shell in then. Returns its output; raises on a problem."""
        writes = _write_files(files, 'echo "#error cannot write $T/{name}"; exit 0', "$T")
        _, out_b, err = self.remote._run(self._resolve() + f'''
OUT={quote(out)}; T="$OUT/.incoming"
{before}
rm -rf "$T"; mkdir -p "$T" || {{ echo "#error cannot create $OUT"; exit 0; }}
{writes}
msg=$("$PY" "$PIO/options.py" check "$T" 2>&1) || {{ rm -rf "$T"; echo "#invalid $msg"; exit 0; }}
for f in "$T"/* "$T"/.[!.]*; do [ -e "$f" ] && mv -f "$f" "$OUT/"; done; rmdir "$T"
{then}
echo "#ok"
''', timeout=timeout)
        text = _text(out_b).strip()
        for line in text.splitlines():
            if line.startswith("#error"):
                raise RemoteError(line[7:])
        if "#invalid" in text:
            raise ValueError(text.split("#invalid", 1)[1].strip().splitlines()[-1])
        if not text.endswith("#ok"):
            raise_remote("could not save the analysis", out_b, err)
        return text[:-3].strip()

    @staticmethod
    def _files(ui, config):
        return {CONFIG_FILE: json.dumps(config, indent=2) + "\n",
                UI_FILE: json.dumps(ui, indent=2) + "\n"}

    def save(self, out_dir, ui, config):
        """Write the analysis settings (checked) without running anything."""
        self._write_and_check(out_dir.rstrip("/"), self._files(ui, config))

    def _refuse_if_running(self):
        return self._alive + '''
j=$(job_of "$OUT")
if job_alive "$j"; then echo "#error job $j is still running for this analysis"; exit 0; fi'''

    def _stop_running(self, job_id=""):
        """Shell: stop the analysis's queued or running job (a live analysis's
        automatic update, replaced by a manual run; job_id when its status
        file no longer names it) and wait until it is gone, so its exit trap
        has written its status before the next job starts."""
        kill = ('kill -TERM -- -"$j" 2>/dev/null || kill -TERM "$j" 2>/dev/null' if self.local
                else 'scancel "$j" 2>/dev/null')
        return self._alive + f'''
j={quote(job_id) if job_id else '$(job_of "$OUT")'}
if job_alive "$j"; then
    {kill}
    for _ in $(seq 1 90); do job_alive "$j" || break; sleep 1; done
    if job_alive "$j"; then echo "#error job $j did not stop within 90 s; try again"; exit 0; fi
    echo "stopped job $j"
fi'''

    def _launch(self):
        return (_LAUNCH_LOCAL if self.local else _LAUNCH_SLURM) + '\necho "#job $id"\n'

    @staticmethod
    def _job_id(text):
        jobs = [ln[5:] for ln in text.splitlines() if ln.startswith("#job ")]
        if not jobs:
            raise RemoteError(f"submission failed: {text[-300:]}")
        return jobs[-1]

    def submit(self, spec, ui, config, launch=True, replace=False):
        """Write the settings and the job for spec (job_script) and start it
        (sbatch, or locally a background process). launch=False writes
        everything but starts nothing (a local analysis copies its report
        first, then calls launch). replace: stop a job still queued or
        running for the analysis (once the settings are found valid) instead
        of refusing."""
        out = spec["out_dir"].rstrip("/")
        files = dict(self._files(ui, config), **{"proteomeio_job.sh": job_script(spec)})
        # A queued or running job keeps the job script it was submitted with
        # (sbatch copies it; bash keeps the replaced file open).
        if replace:
            text = self._write_and_check(out, files, then=(
                self._stop_running() + "\n" + self._launch()) if launch else "", timeout=180)
        else:
            text = self._write_and_check(out, files, before=self._refuse_if_running(),
                                         then=self._launch() if launch else "")
        return self._job_id(text) if launch else ""

    def launch(self, out_dir, replace=False, old_job=""):
        """Start the job already written to out_dir; returns its ID. replace:
        stop the one still running for it (old_job, else the one its status
        file names) first (see submit)."""
        _, out_b, err = self.remote._run(
            f"OUT={quote(out_dir.rstrip('/'))}\n"
            + (self._stop_running(old_job) if replace else self._refuse_if_running())
            + "\n" + self._launch(), timeout=180 if replace else 60)
        text = _text(out_b).strip()
        for line in text.splitlines():
            if line.startswith("#error"):
                raise RemoteError(line[7:])
        return self._job_id(text)

    def schedule(self, spec, ui, config, run_out_dir, live=False, final_report=""):
        """Write the settings and job to out_dir and have autodiann submit it
        when the run in run_out_dir finishes, or with live after every
        interim report (state "waiting" until then). final_report (with
        live): the same analysis also switches to that report and runs once
        the run finishes (follow_up_script finalise)."""
        from .inspect import on_done_write
        out = spec["out_dir"].rstrip("/")
        files = dict(self._files(ui, config), **{
            "proteomeio_job.sh": job_script(spec),
            ".pio_status.json": json.dumps({"state": "waiting", "job_id": "",
                                            "exit_code": None, "updated_at": ""}) + "\n"})
        hook_name = f"proteomeio-{_safe(spec['name'])}.sh"
        hook = on_done_write(run_out_dir, hook_name,
                             follow_up_script(out, report_of(config), live=live),
                             when="on_interim" if live else "on_done")
        if live and final_report:
            hook += "\n" + on_done_write(run_out_dir, hook_name,
                                         follow_up_script(out, final_report, finalise=True))
        # The report does not exist yet, so options.py check is not run here.
        writes = _write_files(files, 'echo "#error cannot write $OUT/{name}"; exit 0')
        _, out_b, err = self.remote._run(f'''
OUT={quote(out)}
mkdir -p "$OUT" || {{ echo "#error cannot create $OUT"; exit 0; }}
{writes}
{hook}
echo ok
''')
        text = _text(out_b).strip()
        if text.startswith("#error"):
            raise RemoteError(text.splitlines()[0][7:])
        if not text.endswith("ok"):
            raise_remote("could not schedule the analysis", out_b, err)

    def status(self, out_dir, job_id, live=False):
        """Job state (status file, Slurm), last log lines and every node's
        state (options.py status). live: a live analysis (runs after each
        interim report rather than when the run finishes)."""
        o = quote(out_dir.rstrip("/"))
        if self.local:
            # The process table stands in for the queue (a running job only).
            queue = (self._alive + 'if job_alive "$j"; then echo "$j|RUNNING|'
                     '$(ps -o etime= -p "$j" | tr -d \' \')||this computer|"; fi; echo "#rc=0"')
            acct = ""
        else:
            queue = '''squeue -h -u "${USER:-$(whoami)}" -o '%i|%T|%M|%l|%N|%r' 2>/dev/null; echo "#rc=$?"'''
            acct = '''if [ -n "$j" ] && command -v sacct >/dev/null 2>&1; then
    sacct -n -P -X -j "$j" -o State,ExitCode,Elapsed 2>/dev/null | head -n 1
fi'''
        _, out, _ = self.remote._run(self._resolve() + f'''
o={o}; j={quote(job_id or "")}
cat "$o/.pio_status.json" 2>/dev/null || echo null
echo {SEP}
s=$(grep -o '"job_id": *"[0-9]*"' "$o/.pio_status.json" 2>/dev/null | grep -o '[0-9][0-9]*'); j=${{s:-$j}}
echo "$j"
echo {SEP}
{queue}
echo {SEP}
{acct}
echo {SEP}
l="$o/proteomeio_$j.log"; [ -f "$l" ] || l=$(ls -1t "$o"/proteomeio_*.log 2>/dev/null | head -n 1)
echo "$l"
[ -n "$l" ] && grep -E '^\\[node |^Done\\.|^Finished|^ERROR|Error' "$l" 2>/dev/null | tail -n 3
echo {SEP}
if [ -f "$PIO/options.py" ]; then "$PY" "$PIO/options.py" status "$o" 2>&1 | tail -c 4000000
else echo "no options.py in $PIO"; fi
''', timeout=120)
        p = (_text(out).split(SEP + "\n") + [""] * 6)[:6]
        st_file = _json_or(p[0].strip()) or {}
        job = p[1].strip() or job_id or ""
        qlines = p[2].strip().splitlines()
        queue_ok = bool(qlines) and qlines[-1] == "#rc=0"
        q = next((ln.split("|")[1:] for ln in qlines
                  if job and ln.split("|")[0] == job), None)
        sacct = p[3].strip().split("|") if p[3].strip() else []
        log_lines = p[4].strip().splitlines()
        state, note = st_file.get("state") or ("unknown" if job else "not submitted"), ""
        if state == "waiting":
            who = "Started on this computer by autodiann-ui (while it is open)" if self.local \
                else "Queued automatically"
            note = (f"{who} when its autodiann run's first interim report is "
                    "written, then again after each later one" if live else
                    f"{who} when its autodiann run finishes")
        elif state in ("failed", "terminated") and st_file.get("note"):
            note = st_file["note"]  # e.g. the report could not be copied
        if q:
            state = "running" if q[0] in ("RUNNING", "COMPLETING") else "queued"
        elif self.local and state == "queued" and not job:
            pass  # marked queued just before the process starts
        elif state in ("queued", "running") and queue_ok:
            state = "lost"
            note = ((f"Process {job} ended without recording how (killed, or the computer "
                     "restarted)") if self.local else
                    (f"Job {job} left the queue without recording how it ended"
                     + (f"; Slurm reports {sacct[0]}" if sacct else "")))
        active = state in ("queued", "running")
        st = _json_or(p[5].strip(), None)
        stage_error = ""
        if not isinstance(st, dict):
            stage_error = p[5].strip()[-500:] or "no node status"
            st = {"nodes": [], "error": stage_error, "config": None, "run": None}
        for n in st.get("nodes") or []:
            if n.get("record"):
                n["record"].pop("params", None)  # the changed list says what differs
            attempt = n.get("attempt") or {}
            if attempt.get("state") != "failed":
                attempt.pop("traceback", None)
            # A node still marked running by a job that has ended was cut off.
            if not active and n.get("state") == "running":
                n["state"] = "interrupted"
            # options.py reports running only when the job runs the saved
            # settings; after an edit it would show stale while the job is
            # still busy with the node (with the settings it started with).
            elif active and attempt.get("state") == "running" and n.get("state") != "running":
                n["state"], n["running_old"] = "running", True
        return {
            "state": state, "active": active, "note": note,
            "job_id": job, "exit_code": st_file.get("exit_code"),
            "updated_at": st_file.get("updated_at", ""),
            "slurm": ({"state": q[0], "elapsed": q[1], "limit": q[2], "nodes": q[3],
                       "reason": q[4] if len(q) > 4 else ""} if q else None),
            "sacct_state": sacct[0] if sacct else "",
            "log": log_lines[0] if log_lines else "",
            "progress": log_lines[1:],
            "nodes": st.get("nodes") or [],
            "stage_error": st.get("error") or stage_error,
            "version": st.get("version") or 2,
            "legacy": st.get("legacy") or [],
            "run": st.get("run"),
            "multiplexed": st.get("multiplexed"),
        }

    def migrate(self, out_dir, config):
        """A version-1 config as the version-2 tree (options.py migrate)."""
        data = quote(json.dumps(config))
        _, out, err = self.remote._run(self._resolve() + f'''
[ -f "$PIO/options.py" ] || {{ echo "#error no options.py in $PIO"; exit 0; }}
printf %s {data} | "$PY" "$PIO/options.py" migrate {quote(out_dir.rstrip("/"))} --stdin 2>&1
''')
        text = _text(out).strip()
        if text.startswith("#error"):
            raise RemoteError(text[7:])
        cfg = _json_or(text.splitlines()[-1] if text else "")
        if not isinstance(cfg, dict) or "nodes" not in cfg:
            raise_remote("could not convert the version-1 analysis settings", out, err)
        return cfg

    def gc(self, out_dir, legacy=False):
        """Delete outputs no node refers to (options.py gc); refuses while a job runs."""
        o = quote(out_dir.rstrip("/"))
        _, out, err = self.remote._run(self._resolve() + self._alive + f'''
OUT={o}
j=$(job_of "$OUT")
if job_alive "$j"; then
    echo "#error job $j is running for this analysis; delete outputs once it ends"; exit 0
fi
"$PY" "$PIO/options.py" gc "$OUT" {"--legacy" if legacy else ""} 2>&1
''')
        text = _text(out).strip()
        if text.startswith("#error"):
            raise RemoteError(text[7:])
        res = _json_or(text.splitlines()[-1] if text else "")
        if not isinstance(res, dict):
            raise_remote("could not delete the outputs", out, err)
        return res

    def node_log(self, out_dir, log, node, lines=400):
        """The part of a job log printed while one node ran (its last *lines*)."""
        if not _NODE_ID.fullmatch(node or ""):
            raise ValueError("Invalid node name")
        _, out, _ = self.remote._run(f'''
l={quote(log)}; case "$l" in /*) ;; *) l={quote(out_dir.rstrip("/"))}/"$l";; esac
[ -f "$l" ] || exit 0
# From the node's last "[node ID step] running" line to the next other node's line.
awk -v n="[node {node} " -v keep={int(lines)} '
    index($0, n) == 1 && / running$/ {{ on = 1; c = 0 }}
    on && index($0, "[node ") == 1 && index($0, n) != 1 {{ on = 0 }}
    on {{ a[c++] = $0 }}
    END {{ s = (c > keep) ? c - keep : 0; for (i = s; i < c; i++) print a[i] }}' "$l"
''', timeout=60)
        return _text(out)

    def protein(self, out_dir, dirs, query):
        """One protein's values across samples: dirs {quant, matrix, qcmat} are
        node folders relative to out_dir (matrix may be ""). query matches a
        Protein.Group or a gene name (protein_genes.csv), case-insensitively."""
        o = out_dir.rstrip("/")
        args = [quote(f"{o}/{dirs[k]}") if dirs.get(k) else "''" for k in ("quant", "matrix", "qcmat")]
        _, out, err = self.remote._run(self._resolve() + f'''
"$ENV/bin/python" - {" ".join(args)} {quote(query)} <<'PYEOF' 2>&1
import json, os, sys
import pyarrow.parquet as pq
quant, matrix, qcmat, q = sys.argv[1:5]
ql = q.strip().lower()
cols = pq.ParquetFile(os.path.join(quant, "quant.parquet")).schema_arrow.names
cols = [c for c in cols if c != "RunID"]
genes = {{}}
gp = os.path.join(quant, "protein_genes.csv")
if os.path.exists(gp):
    import csv
    with open(gp) as fh:
        for r in csv.DictReader(fh):
            pid = r.get("") or r.get("Protein.Group") or next(iter(r.values()))
            genes[pid] = r.get("Genes") or ""
hits = [c for c in cols if ql == c.lower() or ql == genes.get(c, "").lower()]
hits += [c for c in cols if c not in hits and (ql in c.lower() or ql in genes.get(c, "").lower())]
res = {{"matches": [{{"protein": c, "gene": genes.get(c, "")}} for c in hits[:20]]}}
if hits:
    p = hits[0]
    def col(folder, name):
        t = pq.read_table(os.path.join(folder, name), columns=["RunID", p]).to_pydict()
        return dict(zip(t["RunID"], t[p]))
    res["protein"] = p
    res["quant"] = col(quant, "quant.parquet")
    res["quant_se"] = col(quant, "quant_se.parquet")
    if matrix:
        res["corrected"] = col(matrix, "corrected.parquet")
        res["corrected_se"] = col(matrix, "corrected_se.parquet")
    try:
        res["observed"] = col(qcmat, "pcadf_qc.parquet")
    except Exception:
        pass
    import csv
    with open(os.path.join(qcmat, "samples.csv")) as fh:
        res["samples"] = [{{k: r[k] for k in ("Run", "RunID", "Condition", "Batch") if k in r}}
                          for r in csv.DictReader(fh)]
print(json.dumps(res, default=lambda x: None))
PYEOF
''', timeout=120)
        text = _text(out).strip()
        data = _json_or(text.splitlines()[-1] if text else "")
        if not isinstance(data, dict):
            raise_remote("could not read the protein", out, err)
        return data

    def cancel(self, job_id):
        if not self.local:
            return self.remote.cancel(job_id)
        if not re.fullmatch(r"\d+", job_id or ""):
            raise ValueError("no job ID to cancel")
        # The whole process group (python, R); the job's trap records "terminated".
        rc, out, _ = self.remote._run(self._alive + f'''
job_alive {job_id} || {{ echo "process {job_id} is not running"; exit 1; }}
kill -TERM -- -{job_id} 2>/dev/null || kill -TERM {job_id} 2>&1''')
        return rc == 0, _text(out).strip()
