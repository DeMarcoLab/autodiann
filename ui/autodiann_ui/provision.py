"""Installing the autodiann server bundle on the cluster, over the connection.

The client package ships the server bundle (autodiann-server-<version>.tar.gz,
built by packaging/server/build_server.py) in server_bundle/. install()
uploads it in base64 chunks through conn.run (so it works the same over the
ssh ControlMaster and the Windows session transport, resuming an interrupted
upload), unpacks it and starts its install.sh detached on the login node.
Building the conda envs takes a while; status() reads its progress from
PREFIX/install_status.json and install.log.

With slurm (partition, cpus, mem, time), install.sh runs as a Slurm job
instead, for clusters that limit long processes on the login node (the
compute node then needs internet access). Its job id is kept in
PREFIX/install_slurm_job, and squeue tells whether it is still going.
"""

import base64
import hashlib
import json
import tarfile
import threading
from pathlib import Path
from shlex import quote

from .pio import slurm_resources
from .remote import SEP, script

DEFAULT_PREFIX = "~/autodiann-server"
# "Run on this computer": proteomeio and the omics env, installed here. Not
# under the settings folder: conda envs break in paths with spaces.
LOCAL_PREFIX = "~/.autodiann/local"
BUNDLE_DIR = Path(__file__).resolve().parent / "server_bundle"
CHUNK = 3 << 19  # 1.5 MB raw, 2 MB base64 per request
# Building the envs is mostly downloading and unpacking; the time leaves
# room for a slow mirror and for BiocManager compiling an R package.
SLURM_RESOURCES = {"partition": "research", "cpus": "4", "mem": "16G", "time": "04:00:00"}

# Sets $P to the prefix, absolute ("~" expanded).
_PREFIX = '''p={prefix}; case "$p" in "~"*) p="$HOME${{p#\\~}}";; esac
case "$p" in /*) ;; *) p="$HOME/$p";; esac
'''


def _prefix_sh(prefix):
    return _PREFIX.format(prefix=quote(prefix or DEFAULT_PREFIX))


# Prints the Slurm job id and its squeue state (empty when it has ended)
# for an install submitted to Slurm, then y if the install is still going
# (its job is queued or running, or install.sh's pid is alive here), else n.
_ALIVE = '''j=$(cat "$p/install_slurm_job" 2>/dev/null)
js=""; [ -n "$j" ] && js=$(squeue -h -j "$j" -o %T 2>/dev/null | head -n 1)
echo "$j $js"
pid=$(sed -n 's/.*"pid": *\\([0-9][0-9]*\\).*/\\1/p' "$p/install_status.json" 2>/dev/null)
if [ -n "$j" ]; then [ -n "$js" ] && echo y || echo n
else [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && echo y || echo n; fi
'''


_bundle_cache = {}


def bundled(directory=None):
    """The server bundle shipped with this client: {path, name, top, version,
    manifest, size}, or None (e.g. a checkout where it was not built)."""
    d = Path(directory) if directory else BUNDLE_DIR
    found = sorted(d.glob("autodiann-server-*.tar.gz"), key=lambda p: p.stat().st_mtime)
    if not found:
        return None
    path = found[-1]
    key = (str(path), path.stat().st_mtime, path.stat().st_size)
    if key not in _bundle_cache:
        top = path.name[:-len(".tar.gz")]
        with tarfile.open(path) as t:
            f = t.extractfile(f"{top}/manifest.json")
            manifest = json.loads(f.read()) if f else {}
        _bundle_cache[key] = {"path": str(path), "name": path.name, "top": top,
                              "version": manifest.get("version", ""),
                              "manifest": manifest, "size": path.stat().st_size}
    return dict(_bundle_cache[key])


def profile_fields(prefix):
    """Profile settings for a server installed at prefix (absolute)."""
    p = prefix.rstrip("/")
    return {"autodiann_dir": f"{p}/current/autodiann",
            "proteomeio_dir": f"{p}/current/proteomeio",
            "omics_env": f"{p}/envs/omics",
            "inspect_env": f"{p}/envs/alphaviz"}


def local_fields(prefix):
    """Profile settings for proteomeio installed on this computer at prefix."""
    p = prefix.rstrip("/")
    return {"local_proteomeio_dir": f"{p}/current/proteomeio", "local_env": f"{p}/envs/omics"}


def local_installed(prefix=LOCAL_PREFIX):
    """The version installed on this computer at prefix by "Install it on
    this computer" (its absolute prefix and version), or None."""
    p = Path(prefix).expanduser()
    try:
        m = json.loads((p / "current" / "manifest.json").read_text())
    except (OSError, ValueError):
        return None
    if not (p / "current" / "proteomeio" / "process.py").is_file():
        return None
    return {"prefix": str(p), "version": m.get("version", "")}


def prefix_of(autodiann_dir):
    """The install prefix if autodiann_dir is in an installed server bundle
    (PREFIX/current/autodiann), else None."""
    d = (autodiann_dir or "").rstrip("/")
    suffix = "/current/autodiann"
    return d[:-len(suffix)] if d.endswith(suffix) else None


def _json(text):
    try:
        return json.loads(text)
    except ValueError:
        return None


def status(conn, prefix=None):
    """{prefix (absolute), installed (manifest of the current release or
    None), status (install_status.json or None), running, log (tail)}."""
    _, out, _ = conn.run(script(_prefix_sh(prefix) + f'''
echo "$p"; echo {SEP}
cat "$p/current/manifest.json" 2>/dev/null; echo {SEP}
cat "$p/install_status.json" 2>/dev/null; echo {SEP}
''' + _ALIVE + f'''echo {SEP}
tail -n 60 "$p/install.log" 2>/dev/null
'''), timeout=30)
    parts = (out.decode(errors="replace").split(SEP + "\n") + [""] * 5)[:5]
    st = _json(parts[2])
    alive = parts[3].rstrip("\n").split("\n")
    job, _, job_state = alive[0].strip().partition(" ")
    running = alive[-1].strip() == "y"
    slurm = {"job": job, "state": job_state.strip()} if job else None
    if st and st.get("state") == "running" and st.get("pid") is None and not job:
        # pid null: written by install() just before starting install.sh
        # (a Slurm install has its job id by then; squeue decides).
        running = True
    elif st and st.get("state") == "running" and not running:
        st["state"] = "failed"
        st["step"] = (st.get("step") or "") + (
            f" (Slurm job {job} ended: check the log and install_slurm.out)" if job
            else " (the installer stopped: check the log)")
    return {"prefix": parts[0].strip(), "installed": _json(parts[1]), "status": st,
            "running": running, "slurm": slurm, "log": parts[4]}


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


_SIZE = 'f={f}; if [ -f "$f" ]; then wc -c < "$f" | tr -d " "; else echo 0; fi'
_HASH = ('f={f}; {{ sha256sum "$f" 2>/dev/null || shasum -a 256 "$f" 2>/dev/null; }} '
         '| cut -d" " -f1')
_APPEND = '''f={f}
n=$(if [ -f "$f" ]; then wc -c < "$f" | tr -d " "; else echo 0; fi)
[ "$n" = {offset} ] || {{ echo "upload offset mismatch: $n != {offset}" >&2; exit 3; }}
if printf 'YQ==' | base64 -d >/dev/null 2>&1; then dec="base64 -d"; else dec="base64 -D"; fi
$dec >> "$f" <<'__ADUI_B64__'
{data}
__ADUI_B64__
'''


def upload(conn, local, remote_path, progress=None, chunk=CHUNK):
    """Copy the local file to remote_path (absolute), resuming a partial
    copy at remote_path.part; verified by sha256. progress(sent, total)."""
    local = Path(local)
    total = local.stat().st_size
    digest = _sha256(local)
    f, part = quote(remote_path), quote(remote_path + ".part")

    def run(body, timeout=120):
        rc, out, err = conn.run(script(body), timeout=timeout)
        if rc != 0:
            raise RuntimeError(err.strip() or f"remote command failed ({rc})")
        return out.decode(errors="replace").strip()

    if run(_HASH.format(f=f)) == digest:
        if progress:
            progress(total, total)
        return
    offset = int(run(_SIZE.format(f=part)) or 0)
    if offset > total:
        run(f"rm -f {part}")
        offset = 0
    with open(local, "rb") as fh:
        fh.seek(offset)
        while offset < total:
            if progress:
                progress(offset, total)
            data = fh.read(chunk)
            run(_APPEND.format(f=part, offset=offset,
                               data=base64.b64encode(data).decode()), timeout=300)
            offset += len(data)
    if progress:
        progress(total, total)
    got = run(_HASH.format(f=part))
    if got != digest:
        run(f"rm -f {part}")
        raise RuntimeError("the uploaded bundle is corrupt (checksum mismatch); try again")
    run(f"mv -f {part} {f}")


def install(conn, prefix=None, bundle=None, progress=None, env=None, args=(), slurm=None):
    """Upload the bundle and start its installer in the background; returns
    the absolute prefix. env: extra environment for install.sh (tests);
    args: install.sh options (e.g. ["--envs", "omics"]); slurm: resources
    (partition, cpus, mem, time) to run it as a Slurm job, or None to run it
    here (on the login node)."""
    bundle = bundle or bundled()
    if slurm is not None:
        slurm = slurm_resources(slurm, SLURM_RESOURCES)
    if not bundle:
        raise ValueError("This copy of autodiann-ui has no server bundle. Build one with "
                         "packaging/server/build_server.py --into ui/autodiann_ui/server_bundle.")
    rc, out, err = conn.run(script(_prefix_sh(prefix) + '''
mkdir -p "$p/incoming" || exit 1
''' + _ALIVE + '''echo "$p"
'''), timeout=30)
    lines = out.decode(errors="replace").rstrip("\n").split("\n")
    if rc != 0 or len(lines) < 3:
        raise RuntimeError(err.strip() or "could not create the install folder")
    if lines[-2].strip() == "y":
        raise ValueError("An install is already running there.")
    p = lines[-1].strip()
    upload(conn, bundle["path"], f"{p}/incoming/{bundle['name']}", progress)
    exports = "".join(f"export {k}={quote(v)}\n" for k, v in (env or {}).items())
    opts = " ".join(quote(a) for a in args)
    if slurm:
        r = slurm
        start = f'''rm -f "$p/install_slurm.out"
j=$(command sbatch --parsable --job-name=adui-install --partition={quote(r['partition'])} \\
    --cpus-per-task={r['cpus']} --mem={r['mem']} --time={r['time']} \\
    --output="$p/install_slurm.out" --chdir=/ --export=ALL \\
    --wrap="bash $(printf %q "$s") {opts} $(printf %q "$p")" 2>&1) \\
    || {{ echo "sbatch failed: $j" >&2; rm -f "$p/install_status.json"; exit 1; }}
j=${{j%%;*}}
echo "$j" > "$p/install_slurm_job"
'''
    else:
        start = '''if command -v setsid >/dev/null 2>&1; then
    setsid nohup bash "$s" {opts} "$p" >/dev/null 2>&1 </dev/null &
else
    nohup bash "$s" {opts} "$p" >/dev/null 2>&1 </dev/null &
fi
'''.format(opts=opts)
    rc, out, err = conn.run(script(f'''p={quote(p)}
cd "$p/incoming" || exit 1
rm -rf unpack && mkdir unpack && tar -xzf {quote(bundle['name'])} -C unpack || exit 1
s="$p/incoming/unpack/{bundle['top']}/install.sh"
[ -f "$s" ] || {{ echo "install.sh missing from the bundle" >&2; exit 1; }}
rm -f "$p/install_slurm_job"
printf '{{"state": "running", "step": "starting", "version": "{bundle['version']}", "warnings": [], "pid": null}}\\n' \\
    > "$p/install_status.json"
{exports}cd /
{start}echo started
'''), timeout=120)
    if rc != 0 or b"started" not in out:
        raise RuntimeError(err.strip() or "could not start the installer")
    return p


class InstallJob:
    """An upload + start running in a thread, for the UI to poll."""

    def __init__(self, conn, prefix, bundle=None, env=None, args=(), slurm=None):
        self.phase = "uploading"
        self.sent = 0
        self.total = (bundle or bundled() or {}).get("size", 0)
        self.error = ""
        self.prefix = ""
        self._args = (conn, prefix, bundle, env, tuple(args), slurm)
        threading.Thread(target=self._go, daemon=True).start()

    def _progress(self, sent, total):
        self.sent, self.total = sent, total

    def _go(self):
        conn, prefix, bundle, env, args, slurm = self._args
        try:
            self.prefix = install(conn, prefix, bundle, self._progress, env, args, slurm)
            self.phase = "started"
        except Exception as e:  # reported to the page
            self.error = str(e)
            self.phase = "error"

    def to_dict(self):
        return {"phase": self.phase, "sent": self.sent, "total": self.total,
                "error": self.error, "prefix": self.prefix}
