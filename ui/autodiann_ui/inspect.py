"""Raw-data inspection: cache jobs, cache status and lookups for one run.

Raw files are converted to alpharaw HDF files once, by a Slurm array job (one
task per file), followed by a job that indexes the run's DIA-NN report. Both
write to OUT_DIR/inspect. Lookups for one run read small slices of those files
and run directly on the login node; lookups across all runs go through srun.
The cluster side is cluster/inspect_tool.py, sent with every lookup so it
always matches this UI version.
"""

import base64
import re
from pathlib import Path
from shlex import quote

from .pio import slurm_resources
from .remote import SEP, _json_or, _text, raise_remote, resolve_env
from .ssh import RemoteError

TOOL = (Path(__file__).resolve().parent / "cluster" / "inspect_tool.py").read_text()
EOF_MARK = "ADUI_INSPECT_EOF"
assert EOF_MARK not in TOOL

# Per raw file. alpharaw peaks at ~1 GB for a 0.5 GB .raw with 8 processes.
CONVERT_RESOURCES = {"partition": "research", "cpus": "8", "mem": "16G", "time": "00:30:00",
                     "parallel": "8"}
INDEX_RESOURCES = {"cpus": "2", "mem": "16G", "time": "01:00:00"}
COMPARE_RESOURCES = {"cpus": "2", "mem": "4G", "time": "00:10:00"}
SUPPORTED = (".raw", ".mzml")


def cache_dir(out_dir):
    return f"{out_dir.rstrip('/')}/inspect"


def _env_lines(spec):
    return f'''ENV={quote(spec['env_path'])}
export PATH="$ENV/bin:$PATH"
# alpharaw reads Thermo .raw through .NET; use the env's runtime if it has one.
if [ -d "$ENV/lib/dotnet" ]; then
    export DOTNET_ROOT="$ENV/lib/dotnet" ALPHARAW_DOTNET_RUNTIME=coreclr
fi'''


def convert_script(spec):
    """Slurm array job: task i converts line i of todo.tsv (run<TAB>raw path)."""
    r = slurm_resources(spec.get("resources"), CONVERT_RESOURCES)
    c = spec["cache"]
    return f"""#!/bin/bash
#SBATCH --job-name=adui-raw-{spec['name'][:40]}
#SBATCH --partition={r['partition']}
#SBATCH --cpus-per-task={r['cpus']}
#SBATCH --mem={r['mem']}
#SBATCH --time={r['time']}
#SBATCH --output={c}/logs/convert_%A_%a.log
# Written by autodiann-ui: converts one raw file per array task.

C={quote(c)}
{_env_lines(spec)}
line=$(sed -n "${{SLURM_ARRAY_TASK_ID}}p" "$C/todo.tsv")
run=${{line%%$'\\t'*}}
raw=${{line#*$'\\t'}}
echo "convert $run from $raw on $(hostname)"
python "$C/inspect_tool.py" convert "$raw" "$C/raw/$run.hdf" --cpus "${{SLURM_CPUS_PER_TASK:-4}}"
rc=$?
if [ $rc -ne 0 ] && [ ! -f "$C/raw/$run.failed" ]; then
    echo "conversion exited with code $rc (see $C/logs)" > "$C/raw/$run.failed"
fi
exit $rc
"""


def index_script(spec):
    r = slurm_resources(dict(INDEX_RESOURCES, partition=(spec.get("resources") or {}).get("partition", "")),
                        dict(CONVERT_RESOURCES, **INDEX_RESOURCES))
    c = spec["cache"]
    return f"""#!/bin/bash
#SBATCH --job-name=adui-index-{spec['name'][:40]}
#SBATCH --partition={r['partition']}
#SBATCH --cpus-per-task={r['cpus']}
#SBATCH --mem={r['mem']}
#SBATCH --time={r['time']}
#SBATCH --output={c}/logs/index_%j.log
# Written by autodiann-ui: indexes the DIA-NN report for raw-data inspection.
# $1: the report (default: the one the scripts were written for); submit.sh
# passes the interim report for a live update.

C={quote(c)}
R=${{1:-{quote(spec['report'])}}}
{_env_lines(spec)}
python "$C/inspect_tool.py" index "$R" "$C" --tol {float(spec.get('tol') or 20)}
"""


# Shell: one line per raw file the run processed: run, real path, cache state.
# Files autodiann staged under a disambiguated name map back to the real file
# through staged_map.tsv; the run name (as in the report) is the staged name.
_SOURCES = r'''
S="$O/.autodiann_state"; m="$S/staged_map.tsv"; [ -f "$m" ] || m=/dev/null
if [ -f "$S/processed_files.txt" ]; then
    awk -F'\t' 'FILENAME==ARGV[1] {m[$1]=$2; next} {print $0 "\t" (($0 in m) ? m[$0] : $0)}' \
        "$m" "$S/processed_files.txt"
fi | while IFS="$(printf '\t')" read -r listed real; do
    b=${listed##*/}; run=${b%.*}; h="$C/raw/$run.hdf"
    case "$b" in *.raw|*.RAW|*.mzML|*.mzml) ;; *) printf '%s\t%s\tunsupported\n' "$run" "$real"; continue;; esac
    if [ ! -f "$h" ]; then
        if [ -f "$C/raw/$run.failed" ]; then st=failed; else st=missing; fi
    elif [ "$real" -nt "$h" ]; then st=stale
    else st=ok; fi
    printf '%s\t%s\t%s\n' "$run" "$real" "$st"
done
'''


# Shell: "kind id state" for each job in jobs.txt still in the queue.
_JOBS = r'''
if [ -f "$C/jobs.txt" ]; then
    q=$(squeue -h -u "${USER:-$(whoami)}" -o '%F %T' 2>/dev/null)
    while read -r kind id; do
        [ -n "$id" ] || continue
        echo "$q" | awk -v k="$kind" -v j="$id" '$1==j {print k, j, $2}'
    done < "$C/jobs.txt"
fi
'''


def submit_script(spec, out_dir, parallel, partition="research"):
    """Submits conversion of every raw file whose cache is missing, stale or
    failed (all, with argument "reconvert"), then the index job. Prints the
    number of files to convert and jobs.txt, or "#error <reason>" (exit 1).
    Run by the Inspect page, and by autodiann as a follow-up: "live" after
    each interim report (the report is $INSPECT_REPORT; does nothing while
    earlier inspection jobs are still queued, as the next interim report
    catches up), "after" when the run finishes (if such jobs are still
    queued, a small job runs this script again once they have ended: their
    pending array tasks still read todo.tsv, so it cannot be rewritten now)."""
    return f"""#!/bin/bash
# Written by autodiann-ui: submits the raw-data inspection jobs for one run.
O={quote(out_dir)}; C={quote(spec['cache'])}; R=${{INSPECT_REPORT:-{quote(spec['report'])}}}
want="stale|missing|failed"; mode=""
for a in "$@"; do
    case "$a" in reconvert) want="ok|$want" ;; live|after) mode=$a ;; esac
done
[ -f "$R" ] || {{ echo "#error report not found: $R"; exit 1; }}
active=$({_JOBS})
if [ -n "$active" ]; then
    case "$mode" in
        live) echo "inspection jobs are still running; this update is skipped"; exit 0 ;;
        after)
            ids=$(echo "$active" | awk '{{print $2}}' | sort -u | paste -sd: -)
            w=$(command sbatch --parsable --dependency=afterany:$ids --partition={partition} \
                --cpus-per-task=1 --mem=1G --time=00:10:00 --job-name=adui-inspect-after \
                --output="$C/logs/after_%j.log" --wrap "bash $(printf %q "$C/submit.sh")" 2>&1) \
                || {{ echo "#error $w"; exit 1; }}
            echo "inspection jobs $ids are still running; submit.sh runs again after them (job ${{w%%;*}})"
            exit 0 ;;
        *) echo "#error inspection jobs are still running for this run"; exit 1 ;;
    esac
fi
{{ {_SOURCES} }} | awk -F'\t' -v w="^($want)$" '$3 ~ w {{print $1 "\t" $2}}' > "$C/todo.tsv"
n=$(wc -l < "$C/todo.tsv" | tr -d ' ')
cd "$C" || exit 1
: > jobs.txt
dep=""
if [ "$n" -gt 0 ]; then
    a=$(command sbatch --parsable --array=1-$n%{parallel} convert.sh 2>&1) || {{ echo "#error $a"; exit 1; }}
    a=${{a%%;*}}; echo "convert $a" >> jobs.txt; dep="--dependency=afterany:$a"
fi
i=$(command sbatch --parsable $dep index.sh "$R" 2>&1) || {{ echo "#error $i"; exit 1; }}
i=${{i%%;*}}; echo "index $i" >> jobs.txt
echo "$n"; cat jobs.txt
"""


def on_done_write(out_dir, name, script, when="on_done"):
    """Shell writing script as follow-up name of the autodiann run in out_dir:
    when="on_done" runs it once the run finishes, "on_interim" after every
    interim report."""
    h = f"{out_dir.rstrip('/')}/.autodiann_state/{when}"
    return (f'mkdir -p {quote(h)} || {{ echo "#error cannot create {h}"; exit 0; }}\n'
            f"printf %s {quote(base64.b64encode(script.encode()).decode())} | base64 -d > "
            f'{quote(h + "/" + name)} || {{ echo "#error cannot write {h}/{name}"; exit 0; }}')


class InspectRemote:
    """Cluster-side operations for the raw-data cache of one profile."""

    def __init__(self, remote, env):
        self.remote = remote
        self.env = env

    def _jobs_sh(self):
        return _JOBS

    def status(self, out_dir, report):
        o = out_dir.rstrip("/")
        _, out, _ = self.remote._run(f'''
O={quote(o)}; C={quote(cache_dir(o))}; R={quote(report)}
# Until the final report exists, a live run's interim report stands in.
[ -f "$R" ] || {{ [ -f "$O/interim/report.parquet" ] && R="$O/interim/report.parquet"; }}
{_SOURCES}
echo {SEP}
for f in "$C"/raw/*.failed; do
    [ -f "$f" ] && printf '%s\\t%s\\n' "$(basename "$f" .failed)" "$(head -c 400 "$f" | tr '\\n\\t' '  ')"
done
echo {SEP}
{self._jobs_sh()}
echo {SEP}
[ -f "$R" ] && echo report || echo noreport
[ -f "$C/index.h5" ] && echo index || echo noindex
[ -f "$C/qc.json" ] && echo qc || echo noqc
[ -f "$R" ] && [ -f "$C/index.h5" ] && [ "$R" -nt "$C/index.h5" ] && echo stale || echo fresh
echo "$R"
ls -1t "$C"/logs/*.log 2>/dev/null | head -n 1
''')
        p = (_text(out).split(SEP + "\n") + [""] * 4)[:4]
        errors = dict(ln.split("\t", 1) for ln in p[1].splitlines() if "\t" in ln)
        sources = []
        for ln in p[0].splitlines():
            parts = ln.split("\t")
            if len(parts) == 3:
                sources.append({"run": parts[0], "raw": parts[1], "state": parts[2],
                                "error": errors.get(parts[0], "") if parts[2] == "failed" else ""})
        jobs = []
        for ln in p[2].splitlines():
            kind, job, state = (ln.split() + ["", "", ""])[:3]
            j = next((x for x in jobs if x["id"] == job), None)
            if j is None:
                j = {"kind": kind, "id": job, "running": 0, "pending": 0}
                jobs.append(j)
            j["running" if state in ("RUNNING", "COMPLETING") else "pending"] += 1
        flags = p[3].splitlines() + [""] * 6
        report = flags[4] or report
        counts = {}
        for s in sources:
            counts[s["state"]] = counts.get(s["state"], 0) + 1
        return {"cache": cache_dir(o), "report": report, "sources": sources, "counts": counts,
                "jobs": jobs, "active": bool(jobs),
                "report_exists": flags[0] == "report", "index": flags[1] == "index",
                "qc": flags[2] == "qc", "index_stale": flags[3] == "stale", "log": flags[5],
                "interim": report.rstrip("/").endswith("/interim/report.parquet")}

    def qc(self, out_dir):
        text = self.remote.read_file(f"{cache_dir(out_dir)}/qc.json")
        return _json_or(text) if text else None

    def _write_scripts(self, out_dir, report, name, resources, extra="", tol=None):
        """Shell writing the job scripts (and submit.sh) into the cache dir;
        extra runs after them, with $O, $C and $R set. tol: the fragment m/z
        tolerance (ppm) for the index's fragment coverage."""
        o = out_dir.rstrip("/")
        c = cache_dir(o)
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_") or "run"
        spec = {"cache": c, "env_path": self.env_path(), "name": safe, "report": report,
                "resources": resources or {}, "tol": tol}
        r = slurm_resources(resources, CONVERT_RESOURCES)
        if not re.fullmatch(r"\d+", r.get("parallel", "8")):
            raise ValueError("Parallel conversions must be a number.")
        files = {"inspect_tool.py": TOOL, "convert.sh": convert_script(spec),
                 "index.sh": index_script(spec),
                 "submit.sh": submit_script(spec, o, r["parallel"], quote(r["partition"]))}
        writes = "\n".join(
            f"printf %s {quote(base64.b64encode(v.encode()).decode())} | base64 -d > "
            f"\"$C/{k}\" || {{ echo \"#error cannot write $C/{k}\"; exit 0; }}"
            for k, v in files.items())
        return f'''
O={quote(o)}; C={quote(c)}; R={quote(report)}
mkdir -p "$C/raw" "$C/logs" || {{ echo "#error cannot create $C"; exit 0; }}
{writes}
{extra}
'''

    def _call(self, body):
        rc, out, err = self.remote._run(body)
        text = _text(out).strip()
        if not text:
            raise_remote("submission failed", out, err)
        if text.startswith("#error"):
            raise RemoteError(text.splitlines()[0][7:])
        return text

    def prepare(self, out_dir, report, name, resources=None, reconvert=False, tol=None):
        """Write the job scripts and submit conversion of every raw file whose
        cache is missing, stale or failed (all, with reconvert), then the
        index job. Returns the submitted job ids."""
        arg = "reconvert" if reconvert else ""
        text = self._call(self._write_scripts(out_dir, report, name, resources,
                                              f'bash "$C/submit.sh" {arg}; exit 0', tol))
        lines = text.splitlines()
        jobs = dict(ln.split()[:2] for ln in lines[1:] if len(ln.split()) >= 2)
        return {"converting": int(lines[0]), "jobs": jobs}

    def schedule(self, out_dir, report, name, resources=None, tol=None, live=True):
        """Write the job scripts now and have autodiann run submit.sh when the
        run in out_dir finishes (an on_done follow-up) and, with live, after
        every interim report (an on_interim follow-up: converts the new raw
        files and indexes the interim report)."""
        c = cache_dir(out_dir)
        hooks = on_done_write(out_dir, "inspect.sh", f"""#!/bin/bash
# Written by autodiann-ui: build the inspection index for the finished run.
exec bash {quote(c)}/submit.sh after
""")
        if live:
            interim = f"{out_dir.rstrip('/')}/interim/report.parquet"
            hooks += "\n" + on_done_write(out_dir, "inspect.sh", f"""#!/bin/bash
# Written by autodiann-ui: convert new raw files and index the interim report.
INSPECT_REPORT={quote(interim)} exec bash {quote(c)}/submit.sh live
""", when="on_interim")
        self._call(self._write_scripts(out_dir, report, name, resources, hooks + "\necho ok", tol))

    def env_path(self):
        _, out, _ = self.remote._run(resolve_env(self.env) + '''
[ -x "$ENV/bin/python" ] && echo "$ENV"
''')
        path = _text(out).strip()
        if not path:
            raise ValueError(f"Inspection env {self.env!r} not found on the cluster (see Settings).")
        return path

    def cancel(self, out_dir):
        c = cache_dir(out_dir)
        rc, out, err = self.remote._run(f'''
C={quote(c)}
ids=$({{ {self._jobs_sh()} }} | awk '{{print $2}}' | sort -u)
[ -n "$ids" ] && scancel $ids 2>&1
echo done
''')
        return _text(out).strip()

    def query(self, out_dir, op, args, slurm=None, timeout=60):
        """Run one lookup subcommand of inspect_tool.py; returns its JSON.

        slurm: None to run on the login node, or a partition name to run it
        as a short srun job (for lookups across all runs)."""
        c = cache_dir(out_dir)
        prefix = ""
        if slurm is not None:
            r = slurm_resources(dict(COMPARE_RESOURCES, partition=slurm),
                                dict(CONVERT_RESOURCES, **COMPARE_RESOURCES))
            prefix = (f"command srun --quiet --immediate=120 --job-name=adui-inspect "
                      f"--partition={r['partition']} --cpus-per-task={r['cpus']} "
                      f"--mem={r['mem']} --time={r['time']} ")
            timeout = max(timeout, 600)
        argv = " ".join(quote(str(a)) for a in [op, c, *args])
        body = (resolve_env(self.env)
                + '[ -x "$ENV/bin/python" ] || { echo \'{"error": "inspection env not found"}\'; exit 0; }\n'
                + f'{prefix}"$ENV/bin/python" - {argv} <<\'{EOF_MARK}\'\n{TOOL}\n{EOF_MARK}\n')
        rc, out, err = self.remote._run(body, timeout=timeout)
        lines = _text(out).strip().splitlines()
        data = _json_or(lines[-1]) if lines else None
        if not isinstance(data, dict):
            raise_remote(f"inspection lookup ({op}) failed", out, err)
        if data.get("error"):
            raise ValueError(data["error"])
        return data
