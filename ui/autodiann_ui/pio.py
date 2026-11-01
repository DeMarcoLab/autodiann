"""proteomeio analyses: module spec, process.py arguments, Slurm job, remote ops.

The UI drives proteomeio's own command line (process.py) unchanged. Each
module below maps to process.py flags; the browser form is built from
MODULES, and build_args turns the saved form into the command line. All
computation runs in a Slurm job (job_script); the login node only writes the
job's inputs, submits it and reads its outputs.
"""

import base64
import json
import re
from shlex import quote

from .remote import SEP, _json_or, _text, raise_remote, resolve_env
from .ssh import RemoteError

DEFAULT_RESOURCES = {"partition": "research", "cpus": "8", "mem": "64G", "time": "12:00:00"}

# Field types: bool, int, float, text, list (space-separated), enum, path, multi.
# "toggle" modules have an on/off switch; "always" modules always run.
MODULES = [
    {"id": "load", "title": "Load and clean", "always": True,
     "desc": "Read the DIA-NN report, drop blank/wash runs, apply the precursor and "
             "library q-value filters.",
     "fields": [
         {"key": "contam_keywords", "label": "Exclude runs whose names contain", "type": "list",
          "default": "", "placeholder": "Buffer Chromacare HeLa (proteomeio default)",
          "help": "Space-separated. Blank uses proteomeio's default list."},
     ]},
    {"id": "contaminants", "title": "Contaminant removal", "toggle": True, "default": True,
     "desc": "Remove contaminant protein groups and groups sharing precursors with them.",
     "fields": [
         {"key": "contam_tag", "label": "Contaminant tag", "type": "enum", "default": "auto",
          "choices": ["auto", "Cont_", "cRAP"],
          "help": "auto detects Cont_ (0602_Universal_Contaminants) or cRAP; must match "
                  "the search FASTA."},
     ]},
    {"id": "run_qc", "title": "Run QC and filtering", "always": True,
     "desc": "QC plots and the per-run protein count filter.",
     "fields": [
         {"key": "min_proteins_per_run", "label": "Minimum proteins per run", "type": "int",
          "default": "2000"},
         {"key": "recompute", "label": "Recompute the cached QC matrix", "type": "bool",
          "default": False,
          "help": "Rerunning into the same output folder otherwise reuses tables/pcadf_qc.csv."},
     ]},
    {"id": "feature_cut", "title": "Feature cut", "toggle": True, "default": True,
     "desc": "Which proteins are kept in the reported matrices (quantification always "
             "uses every QC-passed protein).",
     "fields": [
         {"key": "feature_cut_mode", "label": "Method", "type": "enum", "default": "smooth-min",
          "choices": ["smooth-min", "max-missing"]},
         {"key": "feature_cut_n", "label": "Drop proteins missing in more than N runs",
          "type": "int", "default": "20", "when": {"feature_cut_mode": "max-missing"}},
     ]},
    {"id": "quant", "title": "Quantification (limpa)", "always": True,
     "desc": "limpa dpc / dpcQuant: complete protein matrix with standard errors, "
             "no separate imputation.", "fields": []},
    {"id": "dea", "title": "Differential abundance (limpa dpcDE)", "always": True,
     "desc": "Runs when at least two conditions are assigned. Batch and missingness "
             "correction use the same fit.",
     "fields": [
         {"key": "dea_scheme", "label": "Comparisons", "type": "enum", "default": "pairwise",
          "choices": ["pairwise", "reference", "vs-mean"],
          "labels": {"pairwise": "All pairs", "reference": "Each vs a reference",
                     "vs-mean": "Each vs mean of the others"}},
         {"key": "reference_condition", "label": "Reference condition", "type": "condition",
          "default": "", "when": {"dea_scheme": "reference"}},
         {"key": "missingness_covariate", "label": "Global missingness covariate",
          "type": "bool", "default": True},
         {"key": "pval_thresh", "label": "P-value threshold", "type": "float", "default": "0.01"},
     ]},
    {"id": "plots", "title": "PCA, SE-weighted MDS and volcano plots", "always": True,
     "desc": "Before and after correction; volcano plot per comparison.", "fields": []},
    {"id": "go", "title": "GO enrichment", "toggle": True, "default": True,
     "fields": [
         {"key": "go_method", "label": "Method", "type": "enum",
          "default": "clusterprofiler-universe", "choices": ["clusterprofiler-universe", "gseapy"]},
         {"key": "go_organism", "label": "Organism", "type": "enum", "default": "hsapiens",
          "choices": ["hsapiens", "mmusculus", "rnorvegicus", "drerio", "dmelanogaster",
                      "celegans"]},
         {"key": "go_ontology", "label": "Ontology", "type": "enum", "default": "BP",
          "choices": ["BP", "CC", "MF", "ALL"]},
         {"key": "fc_min", "label": "Min |log2 FC| for GO input", "type": "float", "default": "1.0"},
         {"key": "fc_max", "label": "Max |log2 FC| for GO input", "type": "float", "default": "6.0"},
     ]},
    {"id": "rna", "title": "RNA-protein correlation", "toggle": True, "default": False,
     "fields": [
         {"key": "rna_path", "label": "RNA table (genes x samples CSV)", "type": "path",
          "default": ""},
     ]},
    {"id": "multiplex", "title": "Multiplexed channels (SILAC / plexDIA)", "always": True,
     "multiplex": True,
     "desc": "Shown for reports with a Channel column. Each (run, channel) is a sample.",
     "fields": [
         {"key": "channels", "label": "Channels to analyse, in contrast order", "type": "list",
          "default": "", "placeholder": "all"},
         {"key": "sum_channels", "label": "Sum into a total-protein analysis", "type": "list",
          "default": "", "placeholder": "e.g. M H"},
         {"key": "normalize_channel", "label": "Normalise on spike-in channel", "type": "text",
          "default": ""},
         {"key": "channel_qval", "label": "Channel.Q.Value cutoff", "type": "float",
          "default": "0.01"},
         {"key": "channel_contrasts", "label": "Contrasts", "type": "multi",
          "default": "within interaction between",
          "choices": ["within", "interaction", "between"]},
     ]},
    {"id": "turnover", "title": "Turnover (pulsed SILAC)", "toggle": True, "default": False,
     "multiplex": True,
     "desc": "Fraction new and turnover rates; needs a pulse time per run (samples table).",
     "fields": [
         {"key": "turnover_new", "label": "New-protein channel(s)", "type": "list", "default": "H"},
         {"key": "turnover_old", "label": "Pre-existing channel(s)", "type": "list", "default": "M"},
         {"key": "doubling_time", "label": "Doubling time", "type": "text", "default": "",
          "placeholder": "number, estimate or estimate_by_condition",
          "help": "Same units as time. Enables synthesis/degradation rates."},
         {"key": "turnover_use_imputed", "label": "Use limpa-imputed values", "type": "bool",
          "default": False},
     ]},
]


def defaults():
    """Default form state: {"modules": {id: on}, "values": {key: value}}."""
    mods = {m["id"]: m.get("default", True) for m in MODULES if m.get("toggle")}
    vals = {f["key"]: f["default"] for m in MODULES for f in m["fields"]}
    return {"modules": mods, "values": vals}


def _num(value, kind, label):
    try:
        return str(int(value) if kind == "int" else float(value))
    except (TypeError, ValueError):
        raise ValueError(f"{label} must be a number (got {value!r})")


def build_args(params, multiplexed):
    """process.py options (after report and output dir) for saved form params."""
    d = defaults()
    on = dict(d["modules"], **(params.get("modules") or {}))
    v = dict(d["values"], **(params.get("values") or {}))
    words = lambda k: str(v.get(k) or "").replace(",", " ").split()  # noqa: E731
    args = []

    if words("contam_keywords"):
        args += ["--contam-keywords", *words("contam_keywords")]
    if on["contaminants"]:
        args += ["--contam-tag", v["contam_tag"] or "auto"]
    else:
        args.append("--no-remove-contaminants")

    args += ["--min-proteins-per-run",
             _num(v["min_proteins_per_run"], "int", "Minimum proteins per run")]
    if v["recompute"]:
        args.append("--recompute")

    if not on["feature_cut"]:
        args += ["--feature-cut", "false"]
    elif v["feature_cut_mode"] == "max-missing":
        args += ["--feature-cut", _num(v["feature_cut_n"], "int", "Feature cut N")]
    else:
        args += ["--feature-cut", "true"]

    if v["dea_scheme"] == "reference":
        if not v.get("reference_condition"):
            raise ValueError("Choose a reference condition, or another comparison scheme.")
        args += ["--reference-condition", v["reference_condition"]]
    elif v["dea_scheme"] == "vs-mean":
        args.append("--dea-vs-mean")
    if not v["missingness_covariate"]:
        args.append("--no-missingness-covariate")
    args += ["--pval-thresh", _num(v["pval_thresh"], "float", "P-value threshold")]

    if on["go"]:
        args += ["--go-method", v["go_method"], "--organism", v["go_organism"],
                 "--go-ontology", v["go_ontology"],
                 "--fc-min", _num(v["fc_min"], "float", "Min |log2 FC|"),
                 "--fc-max", _num(v["fc_max"], "float", "Max |log2 FC|")]
    else:
        args.append("--no-go-analysis")

    if on["rna"]:
        if not v.get("rna_path"):
            raise ValueError("RNA-protein correlation is on but no RNA table is set.")
        args += ["--rna-path", v["rna_path"]]

    if multiplexed:
        if words("channels"):
            args += ["--channels", ",".join(words("channels"))]
        if words("sum_channels"):
            args += ["--sum-channels", ",".join(words("sum_channels"))]
        if v.get("normalize_channel"):
            args += ["--normalize-channel", v["normalize_channel"].strip()]
        args += ["--channel-qvalue", _num(v["channel_qval"], "float", "Channel q-value")]
        if not words("channel_contrasts"):
            raise ValueError("Choose at least one channel contrast kind.")
        args += ["--channel-contrasts", ",".join(words("channel_contrasts"))]
        if on["turnover"]:
            if not (words("turnover_new") and words("turnover_old")):
                raise ValueError("Turnover needs both new and pre-existing channels.")
            args += ["--turnover-new", ",".join(words("turnover_new")),
                     "--turnover-old", ",".join(words("turnover_old"))]
            dt = str(v.get("doubling_time") or "").strip()
            if dt:
                if dt not in ("estimate", "estimate_by_condition"):
                    dt = _num(dt, "float", "Doubling time")
                args += ["--doubling-time", dt]
            if v["turnover_use_imputed"]:
                args.append("--turnover-use-imputed")
    return args


def metadata_csv(samples, with_time):
    """run,batch,condition[,time] for the included samples."""
    rows = [s for s in samples if s.get("include", True)]
    if not rows:
        raise ValueError("No runs are included in the analysis.")
    lines = ["run,batch,condition" + (",time" if with_time else "")]
    for s in rows:
        cells = [s["run"], (s.get("batch") or "all").strip(),
                 (s.get("condition") or "unknown").strip()]
        if with_time:
            t = str(s.get("time") or "").strip()
            if not t:
                raise ValueError(f"Turnover needs a pulse time for every run ({s['run']}).")
            cells.append(_num(t, "float", f"Time for {s['run']}"))
        lines.append(",".join(_csv_cell(c) for c in cells))
    return "\n".join(lines) + "\n"


def _csv_cell(text):
    text = str(text)
    if re.search(r'[",\n]', text):
        return '"' + text.replace('"', '""') + '"'
    return text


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


def job_script(spec):
    """Slurm batch script running process.py in the conda env.

    spec: name, out_dir, report, proteomeio_dir, env_path, args, resources.
    The job keeps OUT/.pio_status.json current (queued/running/done/failed/
    terminated), like autodiann's status.json.
    """
    r = slurm_resources(spec.get("resources"))
    out = spec["out_dir"].rstrip("/")
    cmd = " ".join(quote(a) for a in [
        f"{spec['proteomeio_dir'].rstrip('/')}/process.py", spec["report"], out,
        "--metadata-csv", f"{out}/metadata.csv", *spec["args"]])
    return f"""#!/bin/bash
#SBATCH --job-name=pio-{_safe(spec['name'])[:40]}
#SBATCH --partition={r['partition']}
#SBATCH --cpus-per-task={r['cpus']}
#SBATCH --mem={r['mem']}
#SBATCH --time={r['time']}
#SBATCH --output={out}/proteomeio_%j.log
# Written by autodiann-ui. Runs proteomeio's process.py for one analysis.

OUT={quote(out)}
ENV={quote(spec['env_path'])}

pio_status() {{
    printf '{{"state": "%s", "job_id": "%s", "exit_code": %s, "updated_at": "%s"}}\\n' \\
        "$1" "${{SLURM_JOB_ID:-}}" "$2" "$(date '+%Y-%m-%dT%H:%M:%S%z')" \\
        > "$OUT/.pio_status.json.tmp" && mv -f "$OUT/.pio_status.json.tmp" "$OUT/.pio_status.json"
}}
pio_exit() {{
    local rc=$?
    if [ "$rc" -eq 0 ]; then pio_status done 0
    elif [ "$rc" -ge 128 ]; then pio_status terminated "$rc"
    else pio_status failed "$rc"; fi
}}
trap pio_exit EXIT
trap 'exit 143' TERM
pio_status running null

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


def follow_up_script(out_dir, report, run_out_dir):
    """autodiann on_done follow-up: once the run has finished, write
    metadata.csv (every run it processed; batch "all", no conditions) and
    submit the analysis job already written to out_dir."""
    out = out_dir.rstrip("/")
    state = f"{run_out_dir.rstrip('/')}/.autodiann_state"
    return f"""#!/bin/bash
# Written by autodiann-ui: queue the proteomeio analysis in {out}
# for the finished autodiann run.
OUT={quote(out)}; R={quote(report)}; S={quote(state)}
[ -f "$R" ] || {{ echo "no report at $R; analysis not queued"; exit 1; }}
l="$S/final_files.txt"; [ -s "$l" ] || l="$S/processed_files.txt"
{{
    echo "run,batch,condition"
    sed -e 's#.*/##' -e 's/\\.[^.]*$//' "$l" | sort -u | awk '{{
        r = $0
        if (r ~ /[",]/) {{ gsub(/"/, "\\"\\"", r); r = "\\"" r "\\"" }}
        print r ",all,unknown"
    }}'
}} > "$OUT/metadata.csv" || exit 1
cd "$OUT" || exit 1
id=$(command sbatch --parsable proteomeio_job.sh 2>&1) || {{ echo "sbatch failed: $id"; exit 1; }}
id=${{id%%;*}}
printf '{{"state": "queued", "job_id": "%s", "exit_code": null, "updated_at": "%s"}}\\n' \\
    "$id" "$(date '+%Y-%m-%dT%H:%M:%S%z')" > "$OUT/.pio_status.json"
echo "queued proteomeio job $id"
"""


class PioRemote:
    """Cluster-side operations for proteomeio analyses (over a Remote)."""

    R_PACKAGES = ["limpa", "arrow", "clusterProfiler"]  # arrow: limpa::readDIANN reads parquet
    ORGDB = {"hsapiens": "org.Hs.eg.db", "mmusculus": "org.Mm.eg.db",
             "rnorvegicus": "org.Rn.eg.db", "drerio": "org.Dr.eg.db",
             "dmelanogaster": "org.Dm.eg.db", "celegans": "org.Ce.eg.db"}

    def __init__(self, remote, proteomeio_dir, env):
        self.remote = remote
        self.pio_dir = proteomeio_dir
        self.env = env

    def _resolve(self):
        # Shell snippet: $PIO and $ENV as absolute paths ("" if not found).
        return f'''
p={quote(self.pio_dir)}; case "$p" in "~"*) p="$HOME${{p#\\~}}";; esac; PIO=$p
''' + resolve_env(self.env)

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
''')
        lines = (_text(out).splitlines() + [""] * 7)[:7]
        pio, env, has_pio, has_py, has_r, has_arrow, rpk = lines
        rpk = set(rpk.split())
        problems = []
        if has_pio != "y":
            problems.append(f"process.py not found in {pio or self.pio_dir}")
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

    def runs(self, report, fallback_list=""):
        """Runs (and channels) in a report: reads only the Run/Channel columns.

        Falls back to the run list autodiann processed (file basenames) when
        the env cannot read parquet yet.
        """
        _, out, err = self.remote._run(self._resolve() + f'''
"$ENV/bin/python" - {quote(report)} <<'PYEOF' 2>&1 || echo "#fail"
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
echo {SEP}
f={quote(fallback_list)}
[ -n "$f" ] && [ -f "$f" ] && sed -e 's#.*/##' -e 's/\\.[^.]*$//' "$f" | sort -u
''', timeout=120)
        first, _, fb = _text(out).partition(SEP + "\n")
        data = _json_or(first.strip().splitlines()[-1] if first.strip() else "")
        if data:
            return data
        runs = [x for x in fb.splitlines() if x.strip()]
        reason = first.strip().splitlines()[-2] if len(first.strip().splitlines()) > 1 else first.strip()
        if runs:
            return {"runs": runs, "channels": [], "source": "autodiann",
                    "note": "Run names from autodiann's processed-file list; the report "
                            f"could not be read ({reason[-200:]})."}
        raise RemoteError(f"could not read runs from {report}: {reason[-300:] or err[-300:]}")

    def load(self, out_dir):
        """Saved UI params of an existing analysis folder, or None."""
        text = self.remote.read_file(f"{out_dir.rstrip('/')}/proteomeio_ui.json")
        return _json_or(text) if text else None

    def submit(self, spec, params, metadata):
        """Write the analysis inputs to out_dir and sbatch the job."""
        out = spec["out_dir"].rstrip("/")
        files = {"metadata.csv": metadata, "proteomeio_job.sh": job_script(spec),
                 "proteomeio_ui.json": json.dumps(params, indent=2) + "\n"}
        writes = "\n".join(
            f"printf %s {quote(base64.b64encode(v.encode()).decode())} | base64 -d > "
            f"\"$OUT/{k}\" || exit 1" for k, v in files.items())
        rc, out_b, err = self.remote._run(f'''
OUT={quote(out)}
mkdir -p "$OUT" || {{ echo "#error cannot create $OUT"; exit 0; }}
if [ -f "$OUT/.pio_status.json" ]; then
    j=$(grep -o '"job_id": *"[0-9]*"' "$OUT/.pio_status.json" | grep -o '[0-9][0-9]*')
    if [ -n "$j" ] && [ -n "$(squeue -h -j "$j" -o %i 2>/dev/null)" ]; then
        echo "#error job $j is still running for this output folder"; exit 0
    fi
fi
{writes}
cd "$OUT" && id=$(command sbatch --parsable proteomeio_job.sh 2>&1) || {{ echo "#error $id"; exit 0; }}
id=${{id%%;*}}
printf '{{"state": "queued", "job_id": "%s", "exit_code": null, "updated_at": "%s"}}\\n' \\
    "$id" "$(date '+%Y-%m-%dT%H:%M:%S%z')" > "$OUT/.pio_status.json"
echo "$id"
''')
        text = _text(out_b).strip()
        if rc != 0 or not text:
            raise_remote("submission failed", out_b, err)
        if text.startswith("#error"):
            raise RemoteError(text[7:])
        return text.splitlines()[-1]

    def schedule(self, spec, params, run_out_dir):
        """Write the analysis job to out_dir and have autodiann submit it when
        the run in run_out_dir finishes (state "waiting" until then)."""
        from .inspect import on_done_write
        out = spec["out_dir"].rstrip("/")
        files = {"proteomeio_job.sh": job_script(spec),
                 "proteomeio_ui.json": json.dumps(params, indent=2) + "\n",
                 ".pio_status.json": json.dumps({"state": "waiting", "job_id": "",
                                                 "exit_code": None, "updated_at": ""}) + "\n"}
        writes = "\n".join(
            f"printf %s {quote(base64.b64encode(v.encode()).decode())} | base64 -d > "
            f"\"$OUT/{k}\" || {{ echo \"#error cannot write $OUT/{k}\"; exit 0; }}"
            for k, v in files.items())
        hook = on_done_write(run_out_dir, f"proteomeio-{_safe(spec['name'])}.sh",
                             follow_up_script(out, spec["report"], run_out_dir))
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

    def status(self, out_dir, job_id):
        """Status file, Slurm state, last progress line and output files."""
        o = quote(out_dir.rstrip("/"))
        _, out, _ = self.remote._run(f'''
o={o}; j={quote(job_id or "")}
cat "$o/.pio_status.json" 2>/dev/null || echo null
echo {SEP}
s=$(grep -o '"job_id": *"[0-9]*"' "$o/.pio_status.json" 2>/dev/null | grep -o '[0-9][0-9]*'); j=${{s:-$j}}
echo "$j"
echo {SEP}
squeue -h -u "${{USER:-$(whoami)}}" -o '%i|%T|%M|%l|%N|%r' 2>/dev/null; echo "#rc=$?"
echo {SEP}
if [ -n "$j" ] && command -v sacct >/dev/null 2>&1; then
    sacct -n -P -X -j "$j" -o State,ExitCode,Elapsed 2>/dev/null | head -n 1
fi
echo {SEP}
l="$o/proteomeio_$j.log"; [ -f "$l" ] || l=$(ls -1t "$o"/proteomeio_*.log 2>/dev/null | head -n 1)
echo "$l"
[ -n "$l" ] && grep -E '^\\[[0-9]+/[0-9]+\\]|^Done\\.|Error|ERROR' "$l" 2>/dev/null | tail -n 3
echo {SEP}
cd "$o" 2>/dev/null && find . -type f \\( -name '*.png' -o -name '*.csv' -o -name '*.tsv' -o -name '*.parquet' \\) 2>/dev/null | sed 's#^\\./##' | grep -v '^\\.' | sort | head -n 500
''')
        p = (_text(out).split(SEP + "\n") + [""] * 6)[:6]
        st = _json_or(p[0].strip()) or {}
        job = p[1].strip() or job_id or ""
        qlines = p[2].strip().splitlines()
        queue_ok = bool(qlines) and qlines[-1] == "#rc=0"
        q = next((ln.split("|")[1:] for ln in qlines
                  if job and ln.split("|")[0] == job), None)
        sacct = p[3].strip().split("|") if p[3].strip() else []
        log_lines = p[4].strip().splitlines()
        state, note = st.get("state") or ("unknown" if job else "not submitted"), ""
        if state == "waiting":
            note = "Queued automatically when its autodiann run finishes"
        if q:
            state = "running" if q[0] in ("RUNNING", "COMPLETING") else "queued"
        elif state in ("queued", "running") and queue_ok:
            state = "lost"
            note = (f"Job {job} left the queue without recording how it ended"
                    + (f"; Slurm reports {sacct[0]}" if sacct else ""))
        files = [f for f in p[5].splitlines() if f]
        return {
            "state": state, "active": state in ("queued", "running"), "note": note,
            "job_id": job, "exit_code": st.get("exit_code"), "updated_at": st.get("updated_at", ""),
            "slurm": ({"state": q[0], "elapsed": q[1], "limit": q[2], "nodes": q[3],
                       "reason": q[4] if len(q) > 4 else ""} if q else None),
            "sacct_state": sacct[0] if sacct else "",
            "log": log_lines[0] if log_lines else "",
            "progress": log_lines[1:],
            "plots": [f for f in files if f.endswith(".png")],
            "tables": [f for f in files if not f.endswith(".png")],
        }

    def cancel(self, job_id):
        return self.remote.cancel(job_id)
