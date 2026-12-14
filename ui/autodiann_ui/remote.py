"""Operations on the cluster, each one bash script run over the connection.

Scripts avoid GNU-only tools and bash 4 features so they also run (for tests)
on macOS. Values are embedded with shlex.quote; file contents travel base64-
encoded. Multi-part output is split on SEP lines.
"""

import base64
import json
import re
from shlex import quote

from .ssh import RemoteError

SEP = "__ADUI_SEP__"
RUN = "__ADUI_RUN__"

# Printed after the login shell's own startup output; see ssh.check_output.
# The body is wrapped in braces reading /dev/null so bash parses the whole
# script before running it and no command can swallow the rest of it.
_WRAP = "printf '__ADUI_BEGIN__\\n'\n{{\n{body}\n}} </dev/null\n"

# OUT_DIR of a config, absolute (relative paths are taken from its directory).
_RESOLVE_OUT = r'''
resolve_out() {
    ( cd "$(dirname "$1")" 2>/dev/null || exit 0
      . "$1" >/dev/null 2>&1
      o=$(eval echo "${OUT_DIR:-}")
      case "$o" in /*|"") ;; *) o="$PWD/$o" ;; esac
      echo "$o" )
}
'''


def script(body):
    return _WRAP.format(body=body)


def resolve_env(env):
    """Shell snippet setting $ENV to a conda env's absolute path ("" if not
    found). env is a path or an env name."""
    # conda may not be on PATH in a non-login shell (a local analysis on a
    # Mac): try $CONDA_EXE and the usual install folders too.
    return f'''
e={quote(env)}; case "$e" in "~"*) e="$HOME${{e#\\~}}";; esac
ENV=""
if [ -d "$e" ]; then ENV=$e
elif [ -d "$HOME/.conda/envs/$e" ]; then ENV=$HOME/.conda/envs/$e
else
    ENV=$( {{ conda env list 2>/dev/null || "${{CONDA_EXE:-false}}" env list 2>/dev/null; }} \\
        | awk -v n="$e" '$1==n {{print $NF}}')
    if [ -z "$ENV" ]; then
        for r in "$HOME/miniforge3" "$HOME/mambaforge" "$HOME/miniconda3" "$HOME/anaconda3" \\
                 /opt/homebrew/Caskroom/miniforge/base /opt/miniconda3 /opt/anaconda3; do
            [ -d "$r/envs/$e" ] && {{ ENV=$r/envs/$e; break; }}
        done
    fi
fi
'''


def _text(out):
    return out.decode(errors="replace")


def _sections(out):
    return [s.strip("\n") for s in _text(out).split(SEP + "\n")]


def _json_or(text, default=None):
    try:
        return json.loads(text)
    except ValueError:
        return default


class Remote:
    """Cluster-side operations for one host profile."""

    def __init__(self, conn, autodiann_dir):
        self.conn = conn
        self.dir = autodiann_dir.rstrip("/") or "/"

    def _run(self, body, timeout=60):
        return self.conn.run(script(body), timeout=timeout)

    # -- install / schema ---------------------------------------------------

    def check_install(self):
        d = quote(self.dir)
        _, out, _ = self._run(f'''
echo "$HOME"; echo "${{USER:-$(whoami)}}"
[ -f {d}/autodiann.sh ] && echo yes || echo no
[ -f {d}/conf_schema.py ] && echo yes || echo no
command -v sbatch >/dev/null 2>&1 && echo yes || echo no
command -v python3 >/dev/null 2>&1 && echo yes || echo no
''')
        lines = _text(out).splitlines() + [""] * 6
        problems = []
        if lines[2] != "yes":
            problems.append(f"autodiann.sh not found in {self.dir}")
        elif lines[3] != "yes":
            problems.append(f"conf_schema.py not found in {self.dir}; "
                            "update autodiann on the cluster")
        if lines[4] != "yes":
            problems.append("sbatch not found (is this a Slurm login node?)")
        if lines[5] != "yes":
            problems.append("python3 not found on the cluster")
        return {"home": lines[0], "user": lines[1], "problems": problems}

    def schema(self):
        script = self.dir + "/conf_schema.py"
        rc, out, err = self._run(f"python3 {quote(script)} schema")
        data = _json_or(_text(out))
        if rc != 0 or data is None:
            if "No such file" in err or "can't open file" in err:
                raise RemoteError(
                    f"{script} not found on the cluster. Install the current "
                    "autodiann there (conf_schema.py is new), or fix the "
                    "autodiann directory in Settings.")
            raise_remote("could not read the config schema", out, err)
        return data

    def template_text(self):
        rc, out, err = self._run(f"cat {quote(self.dir + '/autodiann.conf')}")
        if rc != 0:
            raise_remote("could not read the template autodiann.conf", out, err)
        return _text(out)

    # -- files ----------------------------------------------------------------

    def read_file(self, path):
        """Contents of a remote text file, or None if it does not exist."""
        p = quote(path)
        rc, out, err = self._run(f"if [ -f {p} ]; then echo 1; cat {p}; else echo 0; fi")
        text = _text(out)
        flag, _, rest = text.partition("\n")
        return rest if flag == "1" else None

    def read_bytes(self, path, limit=30 * 1024 * 1024):
        """Contents of a remote file as bytes (refuses files over limit)."""
        p = quote(path)
        rc, out, err = self._run(f'''
[ -f {p} ] || exit 3
[ "$(wc -c < {p})" -le {int(limit)} ] || exit 4
cat {p}
''', timeout=120)
        if rc == 3:
            raise ValueError(f"File not found: {path}")
        if rc == 4:
            raise ValueError(f"{path} is larger than {limit // (1024 * 1024)} MB; download it instead.")
        if rc != 0:
            raise_remote(f"could not read {path}", out, err)
        return out

    def stat(self, path):
        """(size, integer mtime) of a remote file, or None if it does not exist."""
        _, out, _ = self._run(f'''
p={quote(path)}
[ -f "$p" ] && python3 -c 'import os, sys; s = os.stat(sys.argv[1]); print(s.st_size, int(s.st_mtime))' "$p"
''')
        parts = _text(out).split()
        return (int(parts[0]), int(parts[1])) if len(parts) == 2 and all(x.isdigit() for x in parts) else None

    def fasta_headers(self, path, n=50):
        """The first n header lines of a remote FASTA ("" if unreadable);
        a leading ~ is the remote home."""
        _, out, _ = self._run(f'''
p={quote(path)}; case "$p" in "~"*) p="$HOME${{p#\\~}}";; esac
[ -r "$p" ] && head -c 65536 "$p" | grep '^>' | head -n {int(n)}
''')
        return _text(out)

    def conf_values(self, path):
        rc, out, err = self._run(
            f"python3 {quote(self.dir + '/conf_schema.py')} values {quote(path)}")
        data = _json_or(_text(out))
        if rc != 0 or data is None:
            raise_remote(f"could not read {path}", out, err)
        return data

    def listdir(self, path):
        """{"path": absolute path, "entries": [...]} or {"error": ...}."""
        rc, out, err = self._run(f'''
python3 - {quote(path or "~")} <<'PYEOF'
import json, os, sys
p = os.path.expanduser(sys.argv[1]) or os.path.expanduser("~")
try:
    p = os.path.abspath(p)
    entries = []
    with os.scandir(p) as it:
        for e in it:
            try:
                st = e.stat()
                kind = "dir" if e.is_dir() else "file"
            except OSError:
                st, kind = None, "other"
            entries.append({{"name": e.name, "type": kind,
                            "size": st.st_size if st else 0,
                            "mtime": int(st.st_mtime) if st else 0}})
            if len(entries) >= 5000:
                break
    entries.sort(key=lambda x: (x["type"] != "dir", x["name"].lower()))
    print(json.dumps({{"path": p, "entries": entries}}))
except OSError as ex:
    print(json.dumps({{"path": p, "error": ex.strerror or str(ex)}}))
PYEOF
''')
        data = _json_or(_text(out))
        if data is None:
            raise_remote(f"could not list {path}", out, err)
        return data

    def mkdir(self, path):
        """Create a remote directory (and parents); returns its absolute path."""
        rc, out, err = self._run(f'''
python3 - {quote(path)} <<'PYEOF'
import json, os, sys
p = os.path.abspath(os.path.expanduser(sys.argv[1]))
try:
    os.makedirs(p)
    print(json.dumps({{"path": p}}))
except OSError as ex:
    print(json.dumps({{"path": p, "error": ex.strerror or str(ex)}}))
PYEOF
''')
        data = _json_or(_text(out))
        if data is None:
            raise_remote(f"could not create {path}", out, err)
        if data.get("error"):
            raise ValueError(f"Could not create {data['path']}: {data['error']}")
        return data

    # -- QC runs (qc_runs.py) ------------------------------------------------

    def _qc_vars(self, out_dir, conf):
        o = out_dir.rstrip("/")
        return (f"o={quote(o)}\n"
                f"t={quote(self.dir + '/qc_runs.py')}\n"
                'env="$o/.autodiann_state/diann_env.sh"\n'
                f"conf={quote(conf or '')}\n")

    def qc_summary(self, out_dir, conf=""):
        """QC rows and thresholds of a run (qc_runs.py summary), plus the
        state of a backfill job: {..., backfill: {job_id, state, log}}."""
        rc, out, err = self._run(self._qc_vars(out_dir, conf) + f'''
if [ -f "$t" ]; then python3 "$t" summary --env "$env" --conf "$conf"; else echo '{{"missing": true}}'; fi
echo {SEP}
j=$(cat "$o/qc/backfill_job" 2>/dev/null)
echo "$j"
[ -n "$j" ] && squeue -h -j "$j" -o %T 2>/dev/null
echo {SEP}
[ -f "$o/qc/backfill.log" ] && tail -c 2000 "$o/qc/backfill.log"
''')
        parts = _sections(out) + ["", "", ""]
        data = _json_or(parts[0])
        if data is None:
            raise_remote("could not read the QC metrics", out, err)
        job = parts[1].splitlines() + ["", ""]
        data["backfill"] = {"job_id": job[0].strip(), "state": job[1].strip().lower(),
                            "log": parts[2].strip()}
        return data

    def qc_backfill(self, out_dir, conf="", force=False):
        """Queue a short Slurm job that builds the QC rows from the run's
        reports (qc_runs.py backfill; needs pandas, from the omics env).
        Returns the job id."""
        # dir is PREFIX/current/autodiann and current is a symlink, so PREFIX
        # is the path trimmed as text ("/../.." would resolve into releases/).
        py = self.dir.rstrip("/").rsplit("/", 2)[0] + "/envs/omics/bin/python"
        force_arg = " --force" if force else ""
        rc, out, err = self._run(self._qc_vars(out_dir, conf) + f'''
[ -f "$t" ] || {{ echo "qc_runs.py is not in {self.dir}; update autodiann on the cluster" >&2; exit 3; }}
py={quote(py)}; [ -x "$py" ] || py=python3
part=$(sed -n 's/^SLURM_PARTITION=["'"'"']*\\([^"'"'"' ]*\\).*/\\1/p' "$conf" 2>/dev/null | tail -n 1)
mkdir -p "$o/qc" || exit 1
cmd="$py $t backfill --env $env --conf $conf{force_arg}"
j=$(sbatch --parsable --job-name=autodiann-qc --partition="${{part:-research}}" --cpus-per-task=2 \\
      --mem=16G --time=01:00:00 --output="$o/qc/backfill.log" --wrap "$cmd") || exit 2
j=${{j%%;*}}
echo "$j" > "$o/qc/backfill_job"
echo "$j"
''')
        if rc != 0 or not _text(out).strip():
            raise_remote("could not queue the QC job", out, err)
        return _text(out).strip().splitlines()[-1]

    # -- configure and submit ------------------------------------------------

    def validate(self, analysis_dir, text):
        """Run autodiann.sh --validate on config text, from analysis_dir."""
        b64 = base64.b64encode(text.encode()).decode()
        rc, out, err = self._run(f'''
tmp=$(mktemp "${{TMPDIR:-/tmp}}/autodiann-ui.XXXXXX") || exit 1
printf %s {quote(b64)} | base64 -d > "$tmp"
cd {quote(analysis_dir)} 2>/dev/null || cd
bash {quote(self.dir + '/autodiann.sh')} --validate --json "$tmp"
rm -f "$tmp"
''')
        data = _json_or(_text(out))
        if data is None:
            raise_remote("validation did not run", out, err)
        return data

    def save_and_submit(self, analysis_dir, conf_name, text, submit):
        """Write the config (text=None keeps the existing one) and optionally
        submit it. Submission is refused if validation finds errors; saving
        alone is not. Returns validation, saved, job_id, output, out_dir."""
        a = quote(analysis_dir)
        conf = quote(f"{analysis_dir.rstrip('/')}/{conf_name}")
        write = text is not None
        b64 = base64.b64encode(text.encode()).decode() if write else ""
        rc, out, err = self._run(_RESOLVE_OUT + f'''
mkdir -p {a} 2>/dev/null
cd {a} 2>/dev/null || {{ echo '{{"fatal": "cannot open the analysis directory"}}'; exit 0; }}
conf={conf}
if [ {int(write)} = 1 ]; then
    check="$conf.ui-tmp.$$"
    printf %s {quote(b64)} | base64 -d > "$check" || {{ echo '{{"fatal": "cannot write the config"}}'; exit 0; }}
else
    check="$conf"
fi
echo '{{}}'
echo {SEP}
bash {quote(self.dir + '/autodiann.sh')} --validate --json "$check"
vrc=$?
echo {SEP}
if [ {int(submit)} = 1 ] && [ $vrc -ne 0 ]; then
    [ "$check" != "$conf" ] && rm -f "$check"
    echo not-saved
    exit 0
fi
if [ "$check" != "$conf" ]; then
    if [ -f "$conf" ] && ! cmp -s "$conf" "$check"; then cp -p "$conf" "$conf.bak"; fi
    mv -f "$check" "$conf"
fi
echo saved
echo {SEP}
if [ {int(submit)} = 1 ]; then bash {quote(self.dir + '/autodiann.sh')} "$conf" 2>&1; fi
echo {SEP}
resolve_out "$conf"
''', timeout=120)
        parts = _sections(out) + [""] * 6
        head = _json_or(parts[0], {})
        if head.get("fatal"):
            raise RemoteError(head["fatal"])
        validation = _json_or(parts[1])
        if validation is None:
            raise_remote("validation did not run", out, err)
        m = re.search(r"Submitted batch job (\d+)", parts[3])
        return {"validation": validation, "saved": parts[2] == "saved",
                "job_id": m.group(1) if m else "", "output": parts[3],
                "out_dir": parts[4].strip()}

    def resolve_out_dir(self, conf_path):
        rc, out, err = self._run(_RESOLVE_OUT + f"resolve_out {quote(conf_path)}")
        return _text(out).strip()

    # -- monitor ----------------------------------------------------------------

    def status_many(self, runs):
        """Status of several runs in one round trip.

        runs: list of (out_dir, job_id). Returns (queue_ok, [raw dicts]).
        """
        calls = "\n".join(f"st {quote(o)} {quote(j or '')}" for o, j in runs)
        rc, out, err = self._run(r'''
st() {
    o="$1"; f="$o/.autodiann_state/status.json"
    echo "''' + RUN + r'''"
    if [ -f "$f" ]; then cat "$f"; else echo null; fi
    echo "''' + SEP + r'''"
    cat "$o/.autodiann_state/phase" 2>/dev/null
    echo "''' + SEP + r'''"
    # The first job_id is the run's own; the interim block has another.
    j=$(grep -o '"job_id": *"[0-9]*"' "$f" 2>/dev/null | head -n 1 | grep -o '[0-9][0-9]*')
    j=${j:-$2}; echo "$j"
    echo "''' + SEP + r'''"
    if [ -n "$j" ] && command -v sacct >/dev/null 2>&1; then
        sacct -n -P -X -j "$j" -o State,ExitCode,Elapsed 2>/dev/null | head -n 1
    fi
    echo "''' + SEP + r'''"
    ls -1 "$o/final" 2>/dev/null | head -n 50
    echo "''' + SEP + r'''"
    cat "$o/.autodiann_state/interim_status.json" 2>/dev/null
}
squeue -h -u "${USER:-$(whoami)}" -o '%i|%T|%M|%l|%N|%r' 2>/dev/null
echo "#rc=$?"
''' + calls, timeout=90)
        text = _text(out)
        queue_part, *blocks = text.split(RUN + "\n")
        qlines = queue_part.strip().splitlines()
        queue_ok = bool(qlines) and qlines[-1] == "#rc=0"
        queue = {}
        for line in qlines[:-1]:
            f = line.split("|")
            if len(f) >= 6:
                queue[f[0]] = {"state": f[1], "elapsed": f[2], "limit": f[3],
                               "nodes": f[4], "reason": f[5]}
        results = []
        for block in blocks:
            p = [s.strip("\n") for s in block.split(SEP + "\n")] + [""] * 6
            results.append({"status": _json_or(p[0]), "phase": p[1].strip(),
                            "job_id": p[2].strip(), "sacct": p[3].strip(),
                            "final_files": [x for x in p[4].splitlines() if x],
                            "interim_job": _json_or(p[5].strip(), {}) or {}})
        return queue_ok, queue, results

    def read_log(self, out_dir, log_path, offset, limit=256 * 1024):
        """Bytes of the job log from offset (negative: the last `limit`
        bytes). Returns path, size, start and text."""
        rc, out, err = self._run(f'''
o={quote(out_dir)}; lf={quote(log_path or "")}; off={int(offset)}; max={int(limit)}
if [ -z "$lf" ] || [ ! -f "$lf" ]; then
    lf=$(ls -1t "$o"/autodiann_*.log 2>/dev/null | head -n 1)
fi
echo "$lf"
if [ -n "$lf" ] && [ -f "$lf" ]; then
    size=$(wc -c < "$lf" | tr -d ' ')
    if [ "$off" -lt 0 ] || [ "$off" -gt "$size" ]; then
        off=$(( size > max ? size - max : 0 ))
    fi
    echo "$size"; echo "$off"
    tail -c +$((off + 1)) "$lf" | head -c "$max"
else
    echo -1; echo 0
fi
''')
        path, size, start, data = (out.split(b"\n", 3) + [b""] * 4)[:4]
        return {"path": _text(path), "size": int(size or -1), "start": int(start or 0),
                "end": int(start or 0) + len(data),
                "text": data.decode(errors="replace")}

    def discover(self):
        """autodiann jobs of this user in the queue, with their config/OUT_DIR."""
        rc, out, err = self._run(_RESOLVE_OUT + r'''
squeue -h -u "${USER:-$(whoami)}" -n autodiann -o '%i|%T|%Z' 2>/dev/null |
while IFS='|' read -r id state wd; do
    conf="$wd/autodiann.conf"
    if [ -f "$conf" ]; then o=$(resolve_out "$conf"); else conf=""; o=""; fi
    echo "$id|$state|$wd|$conf|$o"
done
''')
        found = []
        for line in _text(out).splitlines():
            f = line.split("|")
            if len(f) == 5:
                found.append({"job_id": f[0], "state": f[1], "dir": f[2],
                              "conf": f[3], "out_dir": f[4]})
        return found

    # -- control ----------------------------------------------------------------

    def crossrun(self, conf_path):
        c = quote(conf_path)
        rc, out, err = self._run(f'cd "$(dirname {c})" && bash {quote(self.dir + "/crossrun.sh")} {c} 2>&1')
        return rc == 0, _text(out).strip()

    def cancel(self, job_id):
        if not re.fullmatch(r"\d+", job_id or ""):
            raise ValueError("no job ID to cancel")
        rc, out, err = self._run(f"scancel {job_id} 2>&1")
        return rc == 0, _text(out).strip()

    def total_size(self, path):
        rc, out, err = self._run(f"du -sk {quote(path)} 2>/dev/null | cut -f1")
        t = _text(out).strip()
        return int(t) * 1024 if t.isdigit() else 0


def raise_remote(what, out, err=""):
    # stderr says why (e.g. "No such file", a Python traceback); fall back to
    # stdout for scripts that report there.
    detail = (err or "").strip() or _text(out).strip()
    raise RemoteError(f"{what}: {detail[-800:] or 'no output'}")

