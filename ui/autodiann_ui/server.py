"""Local HTTP server: JSON API for the browser UI, plus its static files.

Listens on 127.0.0.1 only. Every /api request must carry the per-install
token (X-Token header) and a localhost Host header, so neither other local
users' pages nor DNS-rebinding sites can drive SSH commands through it.
"""

import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import conffile, focus, inspect, pio, runfiles, update
from .remote import Remote
from .session import default_transport
from .ssh import LocalShell, NotConnected, RemoteError

STATIC = Path(__file__).resolve().parent / "static"
CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript",
                 ".css": "text/css", ".svg": "image/svg+xml"}
ACTIVE = ("queued", "running")


def _interim(block, job, queue_ok, queue):
    """status.json's interim block, with the state of the interim report's
    own job (interim_status.json), which is newer while the main job is busy
    in a search. A job recorded as queued or running that has left the queue
    was killed: failed."""
    out = dict(block)
    if job.get("state"):
        out["state"], out["job_id"] = job["state"], job.get("job_id", "")
    if out.get("state") in ("queued", "running") and queue_ok and out.get("job_id") not in queue:
        out["state"] = "failed"
    if out.get("state") in ("queued", "running"):
        out["pending_files"] = job.get("files")
    return out


def summarize(raw, queue_ok, queue, known_job=""):
    """One run's display state from status.json, the phase file and Slurm."""
    st = raw["status"] or {}
    job = raw["job_id"] or known_job
    phase = st.get("phase") or raw["phase"]
    q = queue.get(job) if job else None
    sacct = raw["sacct"].split("|") if raw["sacct"] else []
    note = ""

    if q:
        # The queue is authoritative while the job is in it; status.json can
        # lag (still "queued" for a moment after the job starts).
        state = "running" if q["state"] in ("RUNNING", "COMPLETING") else "queued"
    elif st.get("state") in ACTIVE:
        if queue_ok:
            state = "lost"
            note = (f"Job {job} is no longer in the Slurm queue, but did not record "
                    "how it ended (killed outright, e.g. node failure or out of memory)")
            if sacct:
                note += f"; Slurm reports {sacct[0]}"
        else:
            state, note = st["state"], "Could not query the Slurm queue"
    elif st.get("state"):
        state = st["state"]
    elif phase == "DONE":
        state = "done"
    elif job:
        state = "stopped"
    else:
        state = "not submitted"

    return {
        "state": state, "active": state in ACTIVE, "note": note,
        "phase": phase, "step": st.get("step", "") if q or state in ACTIVE else "",
        "job_id": job, "slurm": q, "sacct_state": sacct[0] if sacct else "",
        "sacct_exit": sacct[1] if len(sacct) > 1 else "",
        "use_empirical": st.get("use_empirical"),
        "files": st.get("files") or {}, "params": st.get("params") or {},
        "interim": _interim(st.get("interim") or {}, raw.get("interim_job") or {},
                            queue_ok, queue),
        "error": st.get("error", ""), "last_warning": st.get("last_warning", ""),
        "started_at": st.get("started_at", ""), "updated_at": st.get("updated_at", ""),
        "log": st.get("log", ""), "final_files": raw["final_files"],
        "checked_at": int(time.time()),
    }


def ssh_config_hosts():
    """Concrete Host aliases from ~/.ssh/config (no wildcard patterns)."""
    hosts = []
    try:
        for line in (Path.home() / ".ssh" / "config").read_text().splitlines():
            parts = line.strip().split()
            if len(parts) > 1 and parts[0].lower() == "host":
                hosts += [h for h in parts[1:] if not re.search(r"[*?!]", h)]
    except OSError:
        pass
    return hosts


def safe_name(text):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("_") or "run"


def _local_commit():
    """The commit of the checkout this UI runs from ("" if not a checkout)."""
    if update.LOCAL_DIR is None:
        return ""
    try:
        r = subprocess.run(["git", "-C", str(update.LOCAL_DIR), "rev-parse", "--short", "HEAD"],
                           capture_output=True, text=True, timeout=10)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


class App:
    def __init__(self, store, connection_factory=None):
        self.store = store
        self.connection_factory = connection_factory or default_transport()
        self._conns = {}
        self._schemas = {}
        self._pio_specs = {}
        self._lock = threading.Lock()
        self.downloads = {}
        self.url = ""  # the UI's address, set by __main__ (focus after a login)
        self.restart_argv = None  # how to re-exec this server, set by __main__
        self.code_version = _local_commit()

    # -- plumbing -----------------------------------------------------------------

    def profile(self, name=None):
        p = self.store.profile(name)
        if p is None:
            raise ValueError("No cluster profile set up yet (see Settings).")
        return p

    def conn(self, name=None):
        p = self.profile(name)
        with self._lock:
            c = self._conns.get(p["name"])
            if c is None or c.target != p["target"]:
                if c is not None:
                    c.close()
                c = self._conns[p["name"]] = self.connection_factory(p["target"])
            return c

    def remote(self, name=None):
        return Remote(self.conn(name), self.profile(name)["autodiann_dir"])

    def close(self):
        for c in self._conns.values():
            c.close()

    def schema(self):
        name = self.profile()["name"]
        if name not in self._schemas:
            self._schemas[name] = self.remote().schema()
        return self._schemas[name]

    def run_dict(self, r):
        return dict(r, name=r["dir"].rstrip("/").rsplit("/", 1)[-1] or r["out_dir"])

    def refresh(self, runs):
        """Fetch and store fresh summaries for runs (all of one profile)."""
        if not runs:
            return []
        queue_ok, queue, raws = self.remote(runs[0]["profile"]).status_many(
            [(r["out_dir"], r.get("job_id", "")) for r in runs])
        out = []
        for r, raw in zip(runs, raws):
            s = summarize(raw, queue_ok, queue, r.get("job_id", ""))
            out.append(self.run_dict(self.store.update_run(
                r["id"], summary=s, job_id=s["job_id"] or r.get("job_id", ""))))
        return out

    def conf_text(self, remote, conf_path, values, base_path=None):
        """Config text to write at conf_path: values rendered over base_path
        (a config copied from elsewhere) if given, else the existing file,
        else the template."""
        base = None
        if base_path:
            base = remote.read_file(base_path)
            if base is None:
                raise ValueError(f"{base_path} no longer exists.")
        if base is None:
            base = remote.read_file(conf_path)
        if base is None:
            base = remote.template_text()
        return conffile.render(self.migrate(base), values)

    def migrate(self, text):
        """Config text with renamed settings under their current names."""
        return conffile.migrate(text, self.schema().get("renamed") or {})


# -- routes ---------------------------------------------------------------------

ROUTES = []


def route(method, pattern):
    def deco(fn):
        ROUTES.append((method, re.compile(f"^{pattern}$"), fn))
        return fn
    return deco


def _conf_path(body):
    d = (body.get("dir") or "").rstrip("/")
    name = body.get("conf_name") or "autodiann.conf"
    if not d.startswith("/") or "/" in name:
        raise ValueError("The analysis directory must be an absolute path.")
    return d, name, f"{d}/{name}"


@route("GET", "/api/state")
def get_state(app, body, query):
    return {"profiles": app.store.profiles(), "active": app.store.data["active"],
            "download_dir": app.store.data["download_dir"],
            "ssh_hosts": ssh_config_hosts()}


@route("POST", "/api/profiles")
def put_profile(app, body, query):
    p = {k: (body.get(k) or "").strip() for k in ("name", "target", "autodiann_dir")}
    if not all(p.values()):
        raise ValueError("Name, SSH host and autodiann directory are all required.")
    p["proteomeio_dir"] = (body.get("proteomeio_dir") or "").strip()
    p["omics_env"] = (body.get("omics_env") or "").strip() or "omics"
    p["inspect_env"] = (body.get("inspect_env") or "").strip() or "alphaviz"
    if not p["autodiann_dir"].startswith(("/", "~")):
        raise ValueError("The autodiann directory must be an absolute path.")
    old = body.get("old_name") or None
    if old != p["name"] and app.store.profile(p["name"]):
        raise ValueError(f"A profile named {p['name']} already exists.")
    app.store.put_profile(p, old)
    app._schemas.pop(old or p["name"], None)
    return get_state(app, body, query)


@route("DELETE", "/api/profiles/(.+)")
def delete_profile(app, body, query, name):
    app.store.delete_profile(name)
    return get_state(app, body, query)


@route("POST", "/api/active")
def set_active(app, body, query):
    app.store.set_active(body.get("name", ""))
    return get_state(app, body, query)


@route("POST", "/api/settings")
def put_settings(app, body, query):
    d = (body.get("download_dir") or "").strip()
    if d:
        app.store.data["download_dir"] = str(Path(d).expanduser())
        app.store.save()
    return get_state(app, body, query)


# -- code updates (git pull from GitHub) -------------------------------------------

def _update_targets(app):
    """{target: (connection, directory)} for the active profile and this UI."""
    targets = {"local": (LocalShell(), update.LOCAL_DIR)}
    p = app.store.profile()
    if p:
        targets["autodiann"] = (None, p["autodiann_dir"])
        if p.get("proteomeio_dir"):
            targets["proteomeio"] = (None, p["proteomeio_dir"])
    return targets


def _update_check(app, target, action):
    conn, d = _update_targets(app)[target]
    if d is None:
        r = update.parse("error\tthis UI is an installed copy, not a git checkout: "
                         "pull autodiann yourself and reinstall it (or install with pip install -e)")
        r["dir"] = ""
        return r
    try:
        r = update.check(conn or app.conn(), d, action)
    except (NotConnected, RemoteError) as e:
        r = update.parse(f"error\t{e}")
        r["dir"] = str(d)
    if target == "local":
        r["running"] = app.code_version  # the commit this server started from
    return r


def _active_jobs(app):
    """Runs and analyses of the active profile last seen queued or running."""
    name = app.store.data["active"]
    runs = sum(1 for r in app.store.runs(name) if (r.get("summary") or {}).get("active"))
    pios = sum(1 for a in app.store.analyses(name) if (a.get("status") or {}).get("active"))
    return {"runs": runs, "analyses": pios}


@route("GET", "/api/update")
def update_status(app, body, query):
    """Status of each checkout; ?fetch=1 checks GitHub for new commits first."""
    action = "fetch" if query.get("fetch") else "status"
    out = {t: _update_check(app, t, action) for t in _update_targets(app)}
    out["active"] = _active_jobs(app)
    out["can_restart"] = bool(app.restart_argv)
    return out


@route("POST", "/api/update")
def update_pull(app, body, query):
    """Fast-forward body.targets (autodiann, proteomeio, local) to GitHub."""
    targets = _update_targets(app)
    wanted = [t for t in body.get("targets") or [] if t in targets]
    if not wanted:
        raise ValueError("Nothing to update.")
    out = {}
    for t in wanted:
        out[t] = _update_check(app, t, "pull")
        if (out[t].get("pull") or {}).get("ok"):
            name = (app.store.profile() or {}).get("name")
            if t == "autodiann":
                app._schemas.pop(name, None)  # config options may have changed
            elif t == "proteomeio":
                app._pio_specs.clear()  # steps and parameters may have changed
    out["active"] = _active_jobs(app)
    out["can_restart"] = bool(app.restart_argv)
    return out


@route("POST", "/api/restart")
def restart(app, body, query):
    """Restart this server (to run newly pulled UI code) on the same port."""
    if not app.restart_argv:
        raise ValueError("Restart autodiann-ui from its terminal (Ctrl-C, then start it again).")

    def later():
        time.sleep(0.5)  # let this response go out
        print("\nRestarting autodiann-ui with the updated code…", flush=True)
        # SSH master connections persist (ControlPersist), so no new login.
        os.execv(sys.executable, app.restart_argv)
    threading.Thread(target=later, daemon=True).start()
    return {"ok": True}


@route("GET", "/api/connection")
def get_connection(app, body, query):
    if not app.store.profile():
        return {"status": "no_profile", "message": "", "target": ""}
    c = app.conn()
    return {"status": c.status(), "message": c.message, "target": c.target,
            "manual": getattr(c, "manual_command", lambda: "")()}


@route("POST", "/api/connect")
def connect(app, body, query):
    c = app.conn()
    was = c.status()
    if c.connect() == "connecting" and was != "connecting" and app.url:
        # A password / MFA prompt in the terminal: bring it forward, then
        # return to the browser once the login succeeds.
        focus.prompt_then_return(c, app.url)
    return get_connection(app, body, query)


@route("POST", "/api/check")
def check(app, body, query):
    app._schemas.pop(app.profile()["name"], None)
    return app.remote().check_install()


@route("GET", "/api/schema")
def get_schema(app, body, query):
    return app.schema()


@route("GET", "/api/ls")
def ls(app, body, query):
    return app.remote().listdir(query.get("path", ["~"])[0])


@route("POST", "/api/mkdir")
def mkdir(app, body, query):
    path = (body.get("path") or "").strip()
    if not path.startswith(("/", "~")):
        raise ValueError("The new folder must be an absolute path.")
    return app.remote().mkdir(path)


def _base_path(body):
    src = (body.get("base") or "").strip()
    if src and not src.startswith("/"):
        raise ValueError("The config to copy must be an absolute path.")
    return src or None


@route("POST", "/api/conf/load")
def conf_load(app, body, query):
    """Values of the config in the analysis directory, or (with "source") of
    another config to copy from."""
    _, _, path = _conf_path(body)
    remote = app.remote()
    src = _base_path({"base": body.get("source")})
    text = remote.read_file(path)
    exists = text is not None
    if src:
        text = remote.read_file(src)
        if text is None:
            raise ValueError(f"{src} does not exist.")
    return {"conf": path, "source": src, "exists": exists,
            "values": conffile.parse(app.migrate(text)) if text is not None else {}}


@route("POST", "/api/validate")
def validate(app, body, query):
    d, _, path = _conf_path(body)
    remote = app.remote()
    return remote.validate(d, app.conf_text(remote, path, body.get("values") or {}, _base_path(body)))


@route("POST", "/api/submit")
def submit(app, body, query):
    d, name, path = _conf_path(body)
    remote = app.remote()
    text = app.conf_text(remote, path, body.get("values") or {}, _base_path(body))
    res = remote.save_and_submit(d, name, text, bool(body.get("submit")))
    if res["saved"]:
        r = app.store.add_run(app.profile()["name"], path, res["out_dir"], res["job_id"])
        if res["job_id"]:
            res["follow_ups"] = _schedule_follow_ups(app, r, body.get("follow_ups") or {},
                                                     body.get("values") or {})
        res["run"] = app.refresh([app.store.run(r["id"])])[0]
    return res


def _schedule_follow_ups(app, run, follow, values):
    """Queue an analysis and/or the inspection index for when the run finishes
    (autodiann on_done follow-ups). Unless the config turns interim updates
    off, both are also refreshed after every interim report while the run is
    going (on_interim follow-ups): a live analysis of interim/report.parquet,
    whose tree the final analysis takes over when the run finishes, and the
    inspection cache and index. Returns {kind: "" or an error message}."""
    out = {}
    o = run["out_dir"].rstrip("/")
    report = f"{o}/final/report.parquet"
    interim = f"{o}/interim/report.parquet"
    live = str(values.get("INTERIM_UPDATES", "true")).strip().lower() != "false"
    name = app.run_dict(run)["name"]
    if follow.get("analysis"):
        try:
            aname = f"{name}-{time.strftime('%Y-%m-%d')}"
            la = _schedule_analysis(app, run, f"{aname}-live", interim, live=True) if live else None
            a = _schedule_analysis(app, run, aname, report,
                                   clone_from=la["out_dir"] if la else "")
            app.store.update_run(run["id"], auto_analysis=a["id"],
                                 live_analysis=la["id"] if la else "")
            out["analysis"] = ""
        except (ValueError, RemoteError) as e:
            out["analysis"] = str(e)
    if follow.get("inspect"):
        try:
            # The run's optimised mass accuracy is not known yet: MZ_ERROR if set.
            tol = _inspect_tol(app, dict(run, summary={"params": {"mz_error": values.get("MZ_ERROR")}}))
            _inspect(app, run).schedule(run["out_dir"], report, name, tol=tol, live=live)
            app.store.update_run(run["id"], inspect_report=report, auto_inspect=True)
            out["inspect"] = ""
        except (ValueError, RemoteError) as e:
            out["inspect"] = str(e)
    return out


@route("GET", "/api/runs")
def list_runs(app, body, query):
    name = app.store.data["active"]
    return [app.run_dict(r) for r in app.store.runs(name)]


@route("POST", "/api/runs/refresh")
def refresh_runs(app, body, query):
    app.refresh(app.store.runs(app.profile()["name"]))
    return list_runs(app, body, query)


@route("POST", "/api/runs/import")
def import_run(app, body, query):
    conf = (body.get("conf") or "").strip()
    if not conf.startswith("/"):
        raise ValueError("Give the absolute path of the run's config file.")
    remote = app.remote()
    if remote.read_file(conf) is None:
        raise ValueError(f"Config file not found: {conf}")
    out_dir = remote.resolve_out_dir(conf)
    if not out_dir:
        raise ValueError(f"{conf} does not set OUT_DIR.")
    r = app.store.add_run(app.profile()["name"], conf, out_dir, body.get("job_id", ""))
    return app.refresh([r])[0]


@route("POST", "/api/runs/discover")
def discover(app, body, query):
    name = app.profile()["name"]
    found = app.remote().discover()
    for f in found:
        f["known"] = bool(f["conf"] and app.store.find_run(name, f["conf"]))
    return found


@route("GET", "/api/runs/([0-9a-f]+)")
def get_run(app, body, query, run_id):
    r = app.store.run(run_id)
    if query.get("cached"):
        return app.run_dict(r)
    return app.refresh([r])[0]


@route("GET", "/api/runs/([0-9a-f]+)/files")
def run_files(app, body, query, run_id):
    """Per-raw-file status of a run (runfiles), with its live analysis's
    (query analysis=<id>, default the run's live analysis)."""
    r = app.store.run(run_id)
    run = app.refresh([r])[0]
    aid = (query.get("analysis") or [""])[0] or r.get("live_analysis") or ""
    a = next((x for x in app.store.analyses(r["profile"]) if x["id"] == aid), None) if aid else None
    lists = runfiles.read(app.remote(r["profile"]).conn, r["out_dir"], a["out_dir"] if a else "")
    astate, arunning = runfiles.analysis_job(lists) if a else ("", False)
    sm = run.get("summary") or {}
    res = runfiles.classify(lists, sm, arunning)
    has = lists.get("has", [])
    res.update({
        "run": {"active": bool(sm.get("active")), "state": sm.get("state", ""),
                "phase": sm.get("phase", ""), "step": sm.get("step", ""),
                "expected": (sm.get("files") or {}).get("expected"),
                "interim": sm.get("interim") or {}},
        "analysis": {"id": a["id"], "name": a["name"], "state": astate} if a else None,
        "interim_report": "interim_report" in has, "final_report": "final_report" in has,
    })
    return res


@route("DELETE", "/api/runs/([0-9a-f]+)")
def forget_run(app, body, query, run_id):
    app.store.delete_run(run_id)
    return {}


@route("GET", "/api/runs/([0-9a-f]+)/log")
def run_log(app, body, query, run_id):
    r = app.store.run(run_id)
    offset = int(query.get("offset", ["-1"])[0])
    log = query.get("path", [""])[0] or (r.get("summary") or {}).get("log", "")
    return app.remote(r["profile"]).read_log(r["out_dir"], log, offset)


@route("POST", "/api/runs/([0-9a-f]+)/finalize")
def finalize(app, body, query, run_id):
    r = app.store.run(run_id)
    ok, out = app.remote(r["profile"]).crossrun(r["conf"])
    if not ok:
        raise RemoteError(out or "crossrun.sh failed")
    return {"output": out}


@route("POST", "/api/runs/([0-9a-f]+)/cancel")
def cancel(app, body, query, run_id):
    r = app.store.run(run_id)
    ok, out = app.remote(r["profile"]).cancel(r.get("job_id", ""))
    if not ok:
        raise RemoteError(out or "scancel failed")
    return app.refresh([r])[0]


@route("POST", "/api/runs/([0-9a-f]+)/resubmit")
def resubmit(app, body, query, run_id):
    r = app.store.run(run_id)
    d, name = r["conf"].rsplit("/", 1)
    res = app.remote(r["profile"]).save_and_submit(d or "/", name, None, True)
    if res["job_id"]:
        app.store.update_run(run_id, job_id=res["job_id"], out_dir=res["out_dir"] or r["out_dir"])
    res["run"] = app.refresh([app.store.run(run_id)])[0]
    return res


@route("POST", "/api/download")
def download(app, body, query):
    # Owner: a run (folder named after the run) or a proteomeio analysis.
    if body.get("analysis_id"):
        owner = app.store.analysis(body["analysis_id"])
        folder = f"{owner['name']}-proteomeio"
    else:
        owner = app.store.run(body.get("run_id", ""))
        folder = app.run_dict(owner)["name"]
    remote_path = body.get("path") or ""
    if not remote_path.startswith("/"):
        raise ValueError("Remote path must be absolute.")
    dest_dir = Path(app.store.data["download_dir"]) / safe_name(folder)
    dest_dir.mkdir(parents=True, exist_ok=True)
    remote = app.remote(owner["profile"])
    total = remote.total_size(remote_path)
    job = remote.conn.download(remote_path, dest_dir)
    d = {"id": uuid.uuid4().hex[:10], "run_id": owner["id"], "remote": remote_path,
         "dest": str(dest_dir / remote_path.rstrip("/").rsplit("/", 1)[-1]),
         "total": total, "state": "running", "error": "", "started": int(time.time())}
    app.downloads[d["id"]] = d

    def wait():
        ok, err = job.wait()
        d["state"] = "done" if ok else "failed"
        d["error"] = err
    threading.Thread(target=wait, daemon=True).start()
    return d


def _local_size(path):
    p = Path(path)
    if p.is_file():
        return p.stat().st_size
    if p.is_dir():
        return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
    part = Path(f"{path}.part")  # single file still being copied in chunks
    return part.stat().st_size if part.is_file() else 0


@route("GET", "/api/downloads")
def downloads(app, body, query):
    return [dict(d, done_bytes=_local_size(d["dest"]))
            for d in sorted(app.downloads.values(), key=lambda d: -d["started"])]


@route("POST", "/api/reveal")
def reveal(app, body, query):
    root = Path(app.store.data["download_dir"]).resolve()
    p = Path(body.get("path") or root).resolve()
    if p != root and root not in p.parents:
        raise ValueError("Can only reveal files in the download folder.")
    if not p.exists():
        p = root
    root.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(p)])
    elif os.name == "nt":
        subprocess.Popen(["explorer", f"/select,{p}"])
    else:
        subprocess.Popen(["xdg-open", str(p if p.is_dir() else p.parent)])
    return {}


# -- proteomeio analyses ------------------------------------------------------------

def _pio(app, name=None):
    p = app.profile(name)
    if not p.get("proteomeio_dir"):
        raise ValueError("Set the proteomeio directory for this cluster in Settings.")
    return pio.PioRemote(app.remote(p["name"]), p["proteomeio_dir"], p.get("omics_env") or "omics")


def _pio_spec(app, reload=False):
    """The stage spec of the active profile's proteomeio (cached)."""
    name = app.profile()["name"]
    if reload or name not in app._pio_specs:
        app._pio_specs[name] = _pio(app).spec()
    return app._pio_specs[name]


def _report(params):
    return pio.report_of(params.get("config"))


def _analysis_dict(a):
    return dict(a, params=a.get("params") or {})


def _refresh_analysis(app, a):
    s = _pio(app, a["profile"]).status(a["out_dir"], a.get("job_id", ""),
                                       live=a.get("kind") == "live")
    s["checked_at"] = int(time.time())
    return _analysis_dict(app.store.update_analysis(
        a["id"], status=s, job_id=s["job_id"] or a.get("job_id", "")))


def _pio_ui(params):
    """What the UI keeps next to the config (proteomeio_ui.json)."""
    return {k: params.get(k) for k in ("name", "run_id", "resources")}


def _pio_job(app, params, run):
    """(PioRemote, job spec) for saved analysis params; checks the env."""
    args = pio.run_args(run)
    prem = _pio(app)
    env = prem.check()
    if env["problems"]:
        raise ValueError("The cluster environment is not ready: " + "; ".join(env["problems"]))
    return prem, {"name": params["name"], "out_dir": params["out_dir"],
                  "proteomeio_dir": env["proteomeio_dir"], "env_path": env["env_path"],
                  "args": args, "resources": pio.slurm_resources(params.get("resources")),
                  "inputs": pio.inputs_list(pio.report_of(params.get("config")))}


def _pio_params(body):
    name = (body.get("name") or "").strip()
    out_dir = (body.get("out_dir") or "").strip().rstrip("/")
    config = body.get("config")
    if not name:
        raise ValueError("Give the analysis a name.")
    if not out_dir.startswith("/"):
        raise ValueError("The output folder must be an absolute path.")
    if not isinstance(config, dict):
        raise ValueError("No analysis settings were sent.")
    if pio.is_v1(config) or not isinstance(config.get("nodes"), dict):
        raise ValueError("The analysis settings are in an old format; reopen the analysis.")
    if not pio.report_of(config).startswith("/"):
        raise ValueError("The report must be an absolute path.")
    return {"name": name, "out_dir": out_dir, "run_id": body.get("run_id") or "",
            "resources": body.get("resources") or {}, "config": config}


def _put_analysis(app, params, job_id=None):
    fields = dict(name=params["name"], report=_report(params), run_id=params["run_id"],
                  params=params)
    if job_id is not None:
        fields["job_id"] = job_id
    return app.store.put_analysis(app.profile()["name"], params["out_dir"], **fields)


@route("GET", "/api/pio/spec")
def pio_spec(app, body, query):
    return {"spec": _pio_spec(app, bool(query.get("reload"))),
            "resources": pio.DEFAULT_RESOURCES}


@route("GET", "/api/pio")
def pio_list(app, body, query):
    return [_analysis_dict(a) for a in app.store.analyses(app.store.data["active"])]


@route("POST", "/api/pio/refresh")
def pio_refresh(app, body, query):
    for a in app.store.analyses(app.profile()["name"]):
        _refresh_analysis(app, a)
    return pio_list(app, body, query)


@route("POST", "/api/pio/check")
def pio_check(app, body, query):
    return _pio(app).check()


@route("POST", "/api/pio/runs")
def pio_runs(app, body, query):
    report = (body.get("report") or "").strip()
    if not report.startswith("/"):
        raise ValueError("Give the absolute path of report.parquet.")
    fallback = ""
    if body.get("run_id"):
        r = app.store.run(body["run_id"])
        fallback = f"{r['out_dir']}/.autodiann_state/processed_files.txt"
    return _pio(app).runs(report, fallback)


@route("POST", "/api/pio/rna_columns")
def pio_rna_columns(app, body, query):
    path = (body.get("path") or "").strip()
    if not path.startswith("/"):
        raise ValueError("Give the absolute path of the RNA table.")
    return _pio(app).rna_columns(path)


@route("POST", "/api/pio/load")
def pio_load(app, body, query):
    """Open an analysis folder: its settings, converted from the module-based
    UI's format when that is all there is, as a saved analysis."""
    out_dir = (body.get("out_dir") or "").strip().rstrip("/")
    if not out_dir.startswith("/"):
        raise ValueError("Give the absolute path of the analysis folder.")
    prem = _pio(app)
    saved = prem.load(out_dir)
    ui, config = saved["ui"] or {}, saved["config"]
    if config is None and ui.get("values") is not None:
        config = pio.config_from_legacy(ui)
    if config is None:
        raise ValueError(f"No saved analysis ({pio.CONFIG_FILE}) in {out_dir}")
    if pio.is_v1(config):
        config = prem.migrate(out_dir, config)
    params = {"name": ui.get("name") or out_dir.rsplit("/", 1)[-1], "out_dir": out_dir,
              "run_id": ui.get("run_id") or "", "resources": ui.get("resources") or {},
              "config": config}
    return _refresh_analysis(app, _put_analysis(app, params))


@route("POST", "/api/pio/save")
def pio_save(app, body, query):
    params = _pio_params(body)
    _pio(app).save(params["out_dir"], _pio_ui(params), params["config"])
    return _refresh_analysis(app, _put_analysis(app, params))


@route("POST", "/api/pio/submit")
def pio_submit(app, body, query):
    """Save the settings and run stages: body.run = {stages, through, force}."""
    params = _pio_params(body)
    prem, spec = _pio_job(app, params, body.get("run") or {})
    job_id = prem.submit(spec, _pio_ui(params), params["config"])
    return _refresh_analysis(app, _put_analysis(app, params, job_id))


@route("GET", "/api/pio/([0-9a-f]+)")
def pio_get(app, body, query, aid):
    a = app.store.analysis(aid)
    p = a.get("params") or {}
    old = p.get("config")
    if old is None and p.get("values") is not None:
        old = pio.config_from_legacy(p)  # saved by the module-based UI
    if old is not None and pio.is_v1(old):
        # Saved as stages: convert to the tree (outputs of the old stages stay
        # in stages/ until deleted; the tree's nodes start as not run).
        p = dict(p, config=_pio(app, a["profile"]).migrate(a["out_dir"], old), converted=True)
        a = app.store.update_analysis(aid, params=p)
    return _analysis_dict(a) if query.get("cached") else _refresh_analysis(app, a)


@route("POST", "/api/pio/([0-9a-f]+)/cancel")
def pio_cancel(app, body, query, aid):
    a = app.store.analysis(aid)
    ok, out = _pio(app, a["profile"]).cancel(a.get("job_id", ""))
    if not ok:
        raise RemoteError(out or "scancel failed")
    return _refresh_analysis(app, a)


@route("DELETE", "/api/pio/([0-9a-f]+)")
def pio_forget(app, body, query, aid):
    app.store.delete_analysis(aid)
    return {}


@route("POST", "/api/pio/([0-9a-f]+)/gc")
def pio_gc(app, body, query, aid):
    """Delete outputs no node of the saved config refers to (after a branch was
    deleted), and with body.legacy the version-1 stage outputs."""
    a = app.store.analysis(aid)
    res = _pio(app, a["profile"]).gc(a["out_dir"], bool(body.get("legacy")))
    return dict(_refresh_analysis(app, a), removed=res.get("removed", []))


@route("GET", "/api/pio/([0-9a-f]+)/nodelog")
def pio_node_log(app, body, query, aid):
    a = app.store.analysis(aid)
    log = (a.get("status") or {}).get("log") or ""
    node = query.get("node", [""])[0]
    if not log:
        return {"text": ""}
    return {"text": _pio(app, a["profile"]).node_log(a["out_dir"], log, node)}


@route("GET", "/api/pio/([0-9a-f]+)/protein")
def pio_protein(app, body, query, aid):
    """One protein's quantities at a node (the quantification and correction it reads)."""
    a = app.store.analysis(aid)
    node = query.get("node", [""])[0]
    q = (query.get("q", [""])[0] or "").strip()
    if not q:
        raise ValueError("Give a protein or gene name.")
    rows = {n["id"]: n for n in (a.get("status") or {}).get("nodes") or []}
    n = rows.get(node)
    if not n:
        raise ValueError(f"Unknown node {node!r}")
    prov = n.get("providers") or {}
    # The node itself when it makes the matrix, else what it reads.
    own = {"quant": "quant", "correct": "matrix"}.get(n.get("step"))
    dirs = {}
    for art in ("quant", "matrix", "qcmat"):
        row = rows.get(node if art == own else prov.get(art))
        dirs[art] = row.get("dir", "") if row and row.get("state") in ("current", "stale") else ""
    if not dirs["quant"] or not dirs["qcmat"]:
        raise ValueError("Run the quantification first.")
    return _pio(app, a["profile"]).protein(a["out_dir"], dirs, q)


@route("GET", "/api/pio/([0-9a-f]+)/log")
def pio_log(app, body, query, aid):
    a = app.store.analysis(aid)
    log = query.get("path", [""])[0] or ((a.get("status") or {}).get("log") or "")
    if not log:
        return {"path": "", "size": -1, "start": 0, "end": 0, "text": ""}
    return app.remote(a["profile"]).read_log(a["out_dir"], log, int(query.get("offset", ["-1"])[0]))


# -- raw-data inspection ------------------------------------------------------------

def _schedule_analysis(app, run, aname, report, live=False, clone_from=""):
    """Write a proteomeio analysis of report under the run's out_dir and have
    autodiann queue it (pio.PioRemote.schedule). Returns the stored analysis."""
    config = pio.default_config(_pio_spec(app), report)
    params = {"name": aname, "run_id": run["id"],
              "out_dir": f"{run['out_dir'].rstrip('/')}/proteomeio/{pio._safe(aname)}",
              "resources": dict(pio.DEFAULT_RESOURCES), "config": config}
    # The report does not exist yet: switch to the multiplexed workflow if it
    # turns out to be multiplexed.
    prem, spec = _pio_job(app, params, {"adapt": True})
    prem.schedule(spec, _pio_ui(params), config, run["out_dir"], live=live, clone_from=clone_from)
    return app.store.put_analysis(app.profile()["name"], params["out_dir"], name=aname,
                                  report=report, run_id=run["id"], job_id="", params=params,
                                  kind="live" if live else "final")


def _inspect(app, run):
    p = app.profile(run["profile"])
    return inspect.InspectRemote(app.remote(p["name"]), p.get("inspect_env") or "alphaviz")


def _inspect_report(run):
    return run.get("inspect_report") or f"{run['out_dir'].rstrip('/')}/final/report.parquet"


def _inspect_tol(app, run):
    """The run's MS2 mass accuracy (ppm), for matching fragments; 20 if unset."""
    params = (app.run_dict(run).get("summary") or {}).get("params") or {}
    try:
        return float(params.get("mz_error")) or 20.0
    except (TypeError, ValueError):
        return 20.0


@route("GET", "/api/inspect/([0-9a-f]+)")
def inspect_status(app, body, query, run_id):
    r = app.store.run(run_id)
    return dict(_inspect(app, r).status(r["out_dir"], _inspect_report(r)),
                run=app.run_dict(r), resources=r.get("inspect_resources") or inspect.CONVERT_RESOURCES)


@route("GET", "/api/inspect/([0-9a-f]+)/qc")
def inspect_qc(app, body, query, run_id):
    r = app.store.run(run_id)
    return _inspect(app, r).qc(r["out_dir"]) or {}


@route("POST", "/api/inspect/([0-9a-f]+)/prepare")
def inspect_prepare(app, body, query, run_id):
    r = app.store.run(run_id)
    report = (body.get("report") or "").strip() or _inspect_report(r)
    if not report.startswith("/"):
        raise ValueError("The report path must be absolute.")
    resources = {k: str(v) for k, v in (body.get("resources") or {}).items()}
    res = _inspect(app, r).prepare(r["out_dir"], report, app.run_dict(r)["name"],
                                   resources, bool(body.get("reconvert")), _inspect_tol(app, r))
    # An interim report is only a stand-in while the run goes: not remembered,
    # so the Inspect page moves on to the final report once there is one.
    if report.rstrip("/").endswith("/interim/report.parquet"):
        report = r.get("inspect_report") or ""
    app.store.update_run(run_id, inspect_report=report, inspect_resources=dict(
        inspect.CONVERT_RESOURCES, **{k: v for k, v in resources.items() if v}))
    return res


@route("POST", "/api/inspect/([0-9a-f]+)/cancel")
def inspect_cancel(app, body, query, run_id):
    r = app.store.run(run_id)
    return {"output": _inspect(app, r).cancel(r["out_dir"])}


@route("GET", "/api/inspect/([0-9a-f]+)/log")
def inspect_log(app, body, query, run_id):
    r = app.store.run(run_id)
    path = query.get("path", [""])[0]
    if not path:
        return {"path": "", "size": -1, "start": 0, "end": 0, "text": ""}
    return app.remote(r["profile"]).read_log(inspect.cache_dir(r["out_dir"]), path,
                                             int(query.get("offset", ["-1"])[0]))


@route("POST", "/api/inspect/([0-9a-f]+)/query")
def inspect_query(app, body, query, run_id):
    r = app.store.run(run_id)
    op = body.get("op")
    tol = ["--tol", str(float(body.get("tol") or 20))]
    prec = str(body.get("precursor") or "")
    at = []
    if body.get("at"):
        a = body["at"]
        at = ["--at", json.dumps({"run": str(a["run"]), **{k: float(a[k]) for k in ("mz0", "mz1", "rt0", "rt1")},
                                  **{k: float(a[k]) for k in ("fmz0", "fmz1") if a.get(k) is not None},
                                  "iso": int(a.get("iso") or 0)})]
    if op == "search":
        args = [str(body.get("term") or ""), *at]
        if body.get("protein") is not None:
            args += ["--protein", str(body["protein"])]
    elif op == "proteins":
        args = [str(body.get("term") or ""), *at]
    elif op == "protein":
        args = [str(body.get("protein") or "")]
    elif op == "precursor":
        args = [prec]
    elif op == "xic":
        args = [prec, str(body.get("run") or ""), *tol]
    elif op == "spectrum":
        args = [prec, str(body.get("run") or ""), str(float(body.get("rt"))), *tol]
    elif op == "compare":
        args = [prec, *tol]
    elif op == "rtsum":
        args = [str(body.get("run") or ""), str(float(body.get("rt0"))), str(float(body.get("rt1"))),
                *tol, "--levels", str(body.get("levels") or "12")]
        if body.get("mz") is not None:
            args += ["--mz", str(float(body["mz"]))]
    else:
        raise ValueError(f"unknown lookup {op!r}")
    slurm = None
    if op == "compare":
        slurm = (r.get("inspect_resources") or inspect.CONVERT_RESOURCES).get("partition") or "research"
    return _inspect(app, r).query(r["out_dir"], op, args, slurm=slurm)


class Raw:
    """A non-JSON response body (e.g. a plot image)."""

    def __init__(self, data, content_type):
        self.data, self.content_type = data, content_type


RAW_TYPES = {".png": "image/png", ".svg": "image/svg+xml", ".pdf": "application/pdf",
             ".csv": "text/csv; charset=utf-8", ".tsv": "text/tab-separated-values; charset=utf-8",
             ".txt": "text/plain; charset=utf-8", ".json": "application/json"}


@route("GET", "/api/file")
def get_file(app, body, query):
    path = query.get("path", [""])[0]
    ext = Path(path).suffix.lower()
    if not path.startswith("/") or ext not in RAW_TYPES:
        raise ValueError("Only absolute paths to images or tables can be shown.")
    return Raw(app.remote().read_bytes(path), RAW_TYPES[ext])


# -- HTTP -------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "autodiann-ui"
    app = None  # set by make_server

    def log_message(self, format, *args):
        pass  # keep the terminal clear for SSH login prompts

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def do_DELETE(self):
        self.dispatch("DELETE")

    def send_json(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def send_raw(self, raw):
        self.send_response(200)
        self.send_header("Content-Type", raw.content_type)
        self.send_header("Content-Length", str(len(raw.data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw.data)

    def dispatch(self, method):
        port = self.server.server_address[1]
        if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return self.send_json(403, {"error": "bad host"})
        url = urlsplit(self.path)
        if not url.path.startswith("/api/"):
            return self.static(url.path)
        token = self.headers.get("X-Token")
        if url.path == "/api/file" and not token:
            token = (parse_qs(url.query).get("token") or [""])[0]
        if token != self.app.store.data["token"]:
            return self.send_json(401, {"error": "Open the link printed in the terminal "
                                                 "that runs autodiann-ui.",
                                        "code": "bad_token"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}") if n else {}
            query = parse_qs(url.query)
            for m, rx, fn in ROUTES:
                match = rx.match(url.path)
                if m == method and match:
                    result = fn(self.app, body, query, *match.groups())
                    if isinstance(result, Raw):
                        return self.send_raw(result)
                    return self.send_json(200, result)
            self.send_json(404, {"error": "not found"})
        except NotConnected as e:
            self.send_json(409, {"error": str(e), "code": "not_connected"})
        except RemoteError as e:
            self.send_json(502, {"error": str(e)})
        except KeyError as e:
            self.send_json(404, {"error": f"not found: {e}"})
        except ValueError as e:
            self.send_json(400, {"error": str(e)})
        except Exception as e:  # report, keep serving
            traceback.print_exc()
            self.send_json(500, {"error": f"{type(e).__name__}: {e}"})

    def static(self, path):
        name = "index.html" if path in ("/", "") else path.lstrip("/")
        f = (STATIC / name).resolve()
        if STATIC not in f.parents or not f.is_file():
            return self.send_json(404, {"error": "not found"})
        data = f.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", CONTENT_TYPES.get(f.suffix, "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)


def make_server(app, port):
    handler = type("BoundHandler", (Handler,), {"app": app})
    try:
        return ThreadingHTTPServer(("127.0.0.1", port), handler)
    except OSError:
        return ThreadingHTTPServer(("127.0.0.1", 0), handler)
