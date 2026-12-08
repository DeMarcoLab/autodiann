"""Local settings and the list of runs this UI knows about (one JSON file)."""

import json
import os
import secrets
import sys
import threading
import time
import uuid
from pathlib import Path


def config_dir():
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    elif os.name == "nt":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "autodiann-ui"


class Store:
    def __init__(self, path=None):
        self.path = Path(path) if path else config_dir() / "state.json"
        self._lock = threading.RLock()
        self.data = {"token": "", "profiles": [], "active": "", "runs": [], "analyses": [],
                     "download_dir": str(Path.home() / "Downloads" / "autodiann")}
        if self.path.exists():
            self.data.update(json.loads(self.path.read_text()))
        if not self.data["token"]:
            # Persisted so a bookmarked URL keeps working across restarts.
            self.data["token"] = secrets.token_urlsafe(24)
            self.save()
        elif self._adopt_analyses():
            self.save()

    def _adopt_analyses(self, runs=None):
        """Re-link analyses whose run is no longer listed (forgotten and added
        again gets a new id) to the listed run whose out_dir holds them.
        Returns whether anything changed; the caller saves."""
        ids = {r["id"] for r in self.data["runs"]}
        changed = False
        for a in self.data["analyses"]:
            if not a.get("run_id") or a["run_id"] in ids:
                continue
            paths = [a.get("out_dir") or "", a.get("report") or "",
                     ((a.get("params") or {}).get("source_report") or "")]
            r = next((r for r in (runs or self.data["runs"])
                      if r["profile"] == a["profile"] and r.get("out_dir")
                      and any(p.startswith(r["out_dir"].rstrip("/") + "/") for p in paths)), None)
            if r is None:
                continue
            a["run_id"] = r["id"]
            if isinstance(a.get("params"), dict) and a["params"].get("run_id"):
                a["params"]["run_id"] = r["id"]
            slot = {"live": "live_analysis", "final": "auto_analysis"}.get(a.get("kind"))
            if slot and not r.get(slot):
                r[slot] = a["id"]
                if a.get("where") == "local":
                    r["local_follow"] = True
            # One analysis throughout (no "-live" twin from before): it is
            # also the run's final analysis.
            if slot == "live_analysis" and not r.get("auto_analysis") \
                    and not str(a.get("name") or "").endswith("-live"):
                r["auto_analysis"] = a["id"]
            changed = True
        return changed

    def save(self):
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(self.data, f, indent=2)
            os.replace(tmp, self.path)

    # -- profiles ---------------------------------------------------------------

    def profiles(self):
        return self.data["profiles"]

    def profile(self, name=None):
        name = name or self.data["active"]
        for p in self.data["profiles"]:
            if p["name"] == name:
                return p
        return None

    def put_profile(self, profile, old_name=None):
        with self._lock:
            name = old_name or profile["name"]
            self.data["profiles"] = [p for p in self.data["profiles"]
                                     if p["name"] != name]
            self.data["profiles"].append(profile)
            if old_name and old_name != profile["name"]:
                for r in self.data["runs"]:
                    if r["profile"] == old_name:
                        r["profile"] = profile["name"]
            if not self.data["active"] or self.data["active"] == old_name:
                self.data["active"] = profile["name"]
            self.save()

    def delete_profile(self, name):
        with self._lock:
            self.data["profiles"] = [p for p in self.data["profiles"]
                                     if p["name"] != name]
            if self.data["active"] == name:
                self.data["active"] = (self.data["profiles"][0]["name"]
                                       if self.data["profiles"] else "")
            self.save()

    def set_active(self, name):
        with self._lock:
            if not self.profile(name):
                raise ValueError(f"no profile named {name}")
            self.data["active"] = name
            self.save()

    # -- runs -------------------------------------------------------------------

    def runs(self, profile=None):
        return [r for r in self.data["runs"]
                if profile is None or r["profile"] == profile]

    def run(self, run_id):
        for r in self.data["runs"]:
            if r["id"] == run_id:
                return r
        raise KeyError(run_id)

    def find_run(self, profile, conf):
        for r in self.data["runs"]:
            if r["profile"] == profile and r["conf"] == conf:
                return r
        return None

    def add_run(self, profile, conf, out_dir, job_id=""):
        """Register a run (or update the one already using this config)."""
        with self._lock:
            r = self.find_run(profile, conf)
            if r is None:
                r = {"id": uuid.uuid4().hex[:10], "profile": profile,
                     "created_at": int(time.time()), "summary": None}
                self.data["runs"].insert(0, r)
            r.pop("organism", None)  # the config (FASTA) may have changed
            r.update({"conf": conf, "dir": conf.rsplit("/", 1)[0] or "/",
                      "out_dir": out_dir, "job_id": job_id or r.get("job_id", "")})
            self._adopt_analyses([r])
            self.save()
            return r

    def update_run(self, run_id, **fields):
        with self._lock:
            r = self.run(run_id)
            if any(r.get(k) != v for k, v in fields.items()):
                r.update(fields)
                self.save()
            return r

    def delete_run(self, run_id):
        with self._lock:
            self.data["runs"] = [r for r in self.data["runs"] if r["id"] != run_id]
            self.save()

    # -- proteomeio analyses ------------------------------------------------------

    def analyses(self, profile=None):
        return [a for a in self.data["analyses"]
                if profile is None or a["profile"] == profile]

    def analysis(self, analysis_id):
        for a in self.data["analyses"]:
            if a["id"] == analysis_id:
                return a
        raise KeyError(analysis_id)

    def put_analysis(self, profile, out_dir, **fields):
        """Create or update the analysis writing to out_dir."""
        with self._lock:
            a = next((x for x in self.data["analyses"]
                      if x["profile"] == profile and x["out_dir"] == out_dir), None)
            if a is None:
                a = {"id": uuid.uuid4().hex[:10], "profile": profile, "out_dir": out_dir,
                     "created_at": int(time.time()), "status": None}
                self.data["analyses"].insert(0, a)
            a.update(fields)
            self.save()
            return a

    def update_analysis(self, analysis_id, **fields):
        with self._lock:
            a = self.analysis(analysis_id)
            if any(a.get(k) != v for k, v in fields.items()):
                a.update(fields)
                self.save()
            return a

    def delete_analysis(self, analysis_id):
        with self._lock:
            self.data["analyses"] = [a for a in self.data["analyses"]
                                     if a["id"] != analysis_id]
            self.save()
