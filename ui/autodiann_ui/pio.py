"""proteomeio analyses: config, Slurm job, remote ops.

An analysis is a folder on the cluster holding proteomeio's analysis config
(analysis.json), the UI's own settings (proteomeio_ui.json: name, Slurm
resources) and the outputs of proteomeio's stages (stages/<id>/). The stages
and their parameters come from the cluster's proteomeio (options.py describe),
so the browser form always matches the code that runs. All computation runs
in Slurm jobs (job_script: process.py run, for all stale stages or a chosen
subset); the login node only writes the config, validates it with options.py
(standard library only), submits the job and reads stage status.
"""

import base64
import json
import re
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


_STAGE_ID = re.compile(r"[a-z]+")


def run_args(run):
    """process.py run options for {stages: [...], through: id, force: bool}:
    the listed stages (with any stale upstream), stale stages through one, or
    every stale stage."""
    run = run or {}
    stages = [s for s in (run.get("stages") or []) if s]
    through = run.get("through") or ""
    for s in stages + ([through] if through else []):
        if not _STAGE_ID.fullmatch(s):
            raise ValueError(f"Invalid stage name {s!r}")
    args = []
    if stages:
        args += ["--stages", ",".join(stages)]
    elif through:
        args += ["--through", through]
    if run.get("force"):
        args.append("--force")
    return args


def job_script(spec):
    """Slurm batch script running process.py run in the conda env.

    spec: name, out_dir, proteomeio_dir, env_path, args (process.py run
    options), resources. The job keeps OUT/.pio_status.json current
    (queued/running/done/failed/terminated), like autodiann's status.json.
    """
    r = slurm_resources(spec.get("resources"))
    out = spec["out_dir"].rstrip("/")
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


def follow_up_script(out_dir, report):
    """autodiann on_done follow-up: once the run has finished, submit the
    analysis job already written to out_dir (its config has no samples
    table, so every run goes forward with one batch and no conditions)."""
    out = out_dir.rstrip("/")
    return f"""#!/bin/bash
# Written by autodiann-ui: queue the proteomeio analysis in {out}
# for the finished autodiann run.
OUT={quote(out)}; R={quote(report)}
[ -f "$R" ] || {{ echo "no report at $R; analysis not queued"; exit 1; }}
cd "$OUT" || exit 1
id=$(command sbatch --parsable proteomeio_job.sh 2>&1) || {{ echo "sbatch failed: $id"; exit 1; }}
id=${{id%%;*}}
printf '{{"state": "queued", "job_id": "%s", "exit_code": null, "updated_at": "%s"}}\\n' \\
    "$id" "$(date '+%Y-%m-%dT%H:%M:%S%z')" > "$OUT/.pio_status.json"
echo "queued proteomeio job $id"
"""


def default_config(spec, report="", samples=None):
    """A config with every parameter at its default (as the spec gives them)."""
    cfg = json.loads(json.dumps(spec["defaults"]))
    cfg["stages"]["load"]["report"] = report
    if samples is not None:
        cfg["stages"]["qc"]["samples"] = samples
    return cfg


def config_from_legacy(old, spec):
    """Config for analysis settings saved by the module-based UI (modules /
    values / samples), so older analyses open in the staged one."""
    cfg = default_config(spec, old.get("report") or "")
    fields = {}
    for s in spec["stages"]:
        for f in s["fields"]:
            if not f.get("hidden"):
                fields.setdefault(f["key"], []).append((s["id"], f))
    for k, v in (old.get("values") or {}).items():
        if k == "contam_keywords" and not str(v or "").strip():
            continue  # blank meant proteomeio's default list
        for sid, f in fields.get(k, []):
            if f["type"] in ("list", "multi") and isinstance(v, str):
                v = v.replace(",", " ").split()
            cfg["stages"][sid][k] = v
    mods = old.get("modules") or {}
    if mods.get("contaminants") is False:
        cfg["stages"]["load"]["remove_contaminants"] = False
    if mods.get("feature_cut") is False:
        cfg["stages"]["features"]["feature_cut_mode"] = "none"
    for k in cfg.get("enabled", {}):
        if k in mods:
            cfg["enabled"][k] = bool(mods[k])
    samples = old.get("samples") or []
    if samples:
        cfg["stages"]["qc"]["samples"] = [
            {"run": x["run"], "include": x.get("include", True),
             "batch": x.get("batch") or "all", "condition": x.get("condition") or "unknown",
             "time": x.get("time") or None} for x in samples]
    return cfg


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

    def __init__(self, remote, proteomeio_dir, env):
        self.remote = remote
        self.pio_dir = proteomeio_dir
        self.env = env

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
        """{ui, config} saved in an analysis folder (either may be None)."""
        o = out_dir.rstrip("/")
        ui = self.remote.read_file(f"{o}/{UI_FILE}")
        cfg = self.remote.read_file(f"{o}/{CONFIG_FILE}")
        return {"ui": _json_or(ui) if ui else None, "config": _json_or(cfg) if cfg else None}

    def _write_and_check(self, out, files, then="", before=""):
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
''')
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

    def submit(self, spec, ui, config):
        """Write the settings and the job for spec (job_script) and sbatch it."""
        out = spec["out_dir"].rstrip("/")
        files = dict(self._files(ui, config), **{"proteomeio_job.sh": job_script(spec)})
        # A queued or running job keeps the job script it was submitted with.
        text = self._write_and_check(out, files, before='''
if [ -f "$OUT/.pio_status.json" ]; then
    j=$(grep -o '"job_id": *"[0-9]*"' "$OUT/.pio_status.json" | grep -o '[0-9][0-9]*')
    if [ -n "$j" ] && [ -n "$(squeue -h -j "$j" -o %i 2>/dev/null)" ]; then
        echo "#error job $j is still running for this analysis"; exit 0
    fi
fi''', then='''
cd "$OUT" && id=$(command sbatch --parsable proteomeio_job.sh 2>&1) || { echo "#error $id"; exit 0; }
id=${id%%;*}
printf '{"state": "queued", "job_id": "%s", "exit_code": null, "updated_at": "%s"}\\n' \\
    "$id" "$(date '+%Y-%m-%dT%H:%M:%S%z')" > "$OUT/.pio_status.json"
echo "#job $id"
''')
        jobs = [ln[5:] for ln in text.splitlines() if ln.startswith("#job ")]
        if not jobs:
            raise RemoteError(f"submission failed: {text[-300:]}")
        return jobs[-1]

    def schedule(self, spec, ui, config, run_out_dir):
        """Write the settings and job to out_dir and have autodiann submit it
        when the run in run_out_dir finishes (state "waiting" until then)."""
        from .inspect import on_done_write
        out = spec["out_dir"].rstrip("/")
        files = dict(self._files(ui, config), **{
            "proteomeio_job.sh": job_script(spec),
            ".pio_status.json": json.dumps({"state": "waiting", "job_id": "",
                                            "exit_code": None, "updated_at": ""}) + "\n"})
        hook = on_done_write(run_out_dir, f"proteomeio-{_safe(spec['name'])}.sh",
                             follow_up_script(out, config["stages"]["load"]["report"]))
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

    def status(self, out_dir, job_id):
        """Job state (status file, Slurm), last log lines and every stage's
        state (options.py status)."""
        o = quote(out_dir.rstrip("/"))
        _, out, _ = self.remote._run(self._resolve() + f'''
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
[ -n "$l" ] && grep -E '^\\[stage |^Done\\.|^ERROR|Error' "$l" 2>/dev/null | tail -n 3
echo {SEP}
if [ -f "$PIO/options.py" ]; then "$PY" "$PIO/options.py" status "$o" 2>&1 | tail -c 4000000
else echo "no options.py in $PIO"; fi
''', timeout=120)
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
        active = state in ("queued", "running")
        stages = _json_or(p[5].strip(), None)
        stage_error = ""
        if not isinstance(stages, dict):
            stage_error = p[5].strip()[-500:] or "no stage status"
            stages = {"stages": [], "error": stage_error, "config": None, "run": None}
        for s in stages.get("stages") or []:
            if s.get("record"):
                s["record"].pop("params", None)  # the changed list says what differs
            attempt = s.get("attempt") or {}
            if attempt.get("state") != "failed":
                attempt.pop("traceback", None)
            # A stage still marked running by a job that has ended was cut off.
            if not active and s.get("state") == "running":
                s["state"] = "interrupted"
        return {
            "state": state, "active": active, "note": note,
            "job_id": job, "exit_code": st.get("exit_code"), "updated_at": st.get("updated_at", ""),
            "slurm": ({"state": q[0], "elapsed": q[1], "limit": q[2], "nodes": q[3],
                       "reason": q[4] if len(q) > 4 else ""} if q else None),
            "sacct_state": sacct[0] if sacct else "",
            "log": log_lines[0] if log_lines else "",
            "progress": log_lines[1:],
            "stages": stages.get("stages") or [],
            "stage_error": stages.get("error") or stage_error,
            "run": stages.get("run"),
            "multiplexed": stages.get("multiplexed"),
        }

    def cancel(self, job_id):
        return self.remote.cancel(job_id)
