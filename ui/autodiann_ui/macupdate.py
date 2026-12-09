"""macOS: install a newer release over the running app, from inside it.

The app is not signed with a Developer ID, so Gatekeeper blocks a quarantined
copy until the user clicks Privacy & Security > Open Anyway, and that
approval is for one build only. Browsers quarantine what they download, so a
release fetched with the browser asks again at every update. Fetched here
(urllib, or the gh CLI for a private repository) the disk image is not
quarantined, and the copy that replaces this app has any quarantine removed
too (macmove.install): the updated app opens without a prompt.

Steps (a background Job, polled by the page): download the release's .dmg
and check it against its .sha256, mount it, check the app inside is the
expected version, replace this app's bundle with it, then re-exec the server
from the new bundle on the same port (the page reloads itself).
"""

import hashlib
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import macmove, update


def bundle_path(executable=None):
    """The .app bundle this Python runs from (its original path when
    translocated), or None when not running from one."""
    exe = Path(executable or sys.executable).absolute()
    for p in (exe, *exe.parents):
        if p.suffix == ".app" and (p / "Contents" / "Info.plist").is_file():
            return macmove.original_path(p)
    return None


def where(executable=None):
    """{path, reason}: the bundle an update would replace, and why it cannot
    (reason non-empty) be updated in place."""
    if sys.platform != "darwin":
        return {"path": "", "reason": "not macOS"}
    app = bundle_path(executable)
    if app is None:
        return {"path": "", "reason": "not running from Autodiann.app"}
    if macmove.disk_image_of(app):
        return {"path": str(app), "reason": "running from the disk image; move it to Applications first"}
    if not os.access(app.parent, os.W_OK):
        return {"path": str(app), "reason": f"{app.parent} is not writable by this account"}
    return {"path": str(app), "reason": ""}


def bundle_version(app):
    with open(Path(app) / "Contents" / "Info.plist", "rb") as f:
        info = plistlib.load(f)
    return info.get("CFBundleShortVersionString", ""), info.get("CFBundleIdentifier", "")


# -- download -------------------------------------------------------------------------

def _fetch(url, dest, progress=None, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": "autodiann-ui"})
    with urllib.request.urlopen(req, timeout=timeout) as r, open(dest, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        while True:
            b = r.read(1 << 20)
            if not b:
                break
            f.write(b)
            done += len(b)
            if progress:
                progress(done, total)


def _gh_download(tag, names, dest_dir):
    gh = shutil.which("gh")
    if not gh:
        raise RuntimeError("the release could not be downloaded (a private repository?) "
                           "and the gh CLI is not installed")
    cmd = [gh, "release", "download", tag, "-R", update.REPO, "-D", str(dest_dir), "--clobber"]
    for n in names:
        cmd += ["-p", n]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    if r.returncode:
        raise RuntimeError(f"gh release download: {r.stderr.strip() or r.stdout.strip()}")


def download(rel, dest_dir, progress=None):
    """The release's installer and its checksum into dest_dir; the path of
    the installer, its checksum verified when the release has one."""
    asset = rel["asset"]
    dmg = Path(dest_dir) / asset["name"]
    sha = Path(dest_dir) / f"{asset['name']}.sha256"
    try:
        _fetch(asset["url"], dmg, progress)
        if asset.get("sha256_url"):
            _fetch(asset["sha256_url"], sha)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise RuntimeError(f"download: GitHub answered {e.code} {e.reason}")
        names = [asset["name"]] + ([sha.name] if asset.get("sha256_url") else [])
        _gh_download(rel["tag"], names, dest_dir)
    except (urllib.error.URLError, OSError) as e:
        raise RuntimeError(f"download: {getattr(e, 'reason', e)}")
    if sha.is_file():
        want = sha.read_text().split()[0].lower()
        h = hashlib.sha256()
        with open(dmg, "rb") as f:
            for b in iter(lambda: f.read(1 << 20), b""):
                h.update(b)
        if h.hexdigest() != want:
            raise RuntimeError(f"{dmg.name} does not match its published checksum")
    return dmg


# -- install ---------------------------------------------------------------------------

def attach(dmg, mount_root):
    out = subprocess.run(["hdiutil", "attach", "-nobrowse", "-readonly", "-noautoopen",
                          "-mountrandom", str(mount_root), "-plist", str(dmg)],
                         capture_output=True, check=True, timeout=300).stdout
    mounts = [e["mount-point"] for e in plistlib.loads(out).get("system-entities", [])
              if e.get("mount-point")]
    if not mounts:
        raise RuntimeError(f"{Path(dmg).name} mounted no volume")
    return mounts[0]


def detach(mount):
    for _ in range(10):
        if subprocess.run(["hdiutil", "detach", "-quiet", mount], capture_output=True).returncode == 0:
            return
        time.sleep(1)
    subprocess.run(["hdiutil", "detach", "-force", "-quiet", mount], capture_output=True)


def install_dmg(dmg, app, version):
    """Replace the bundle at app with the one in dmg, which must be the
    expected version of the same app."""
    app = Path(app)
    _, bundle_id = bundle_version(app)
    with tempfile.TemporaryDirectory(prefix="autodiann-mnt-") as root:
        mount = attach(dmg, root)
        try:
            found = sorted(Path(mount).glob("*.app"))
            if not found:
                raise RuntimeError(f"no app in {Path(dmg).name}")
            new_ver, new_id = bundle_version(found[0])
            if bundle_id and new_id != bundle_id:
                raise RuntimeError(f"{found[0].name} is {new_id}, not {bundle_id}")
            if version and new_ver != version:
                raise RuntimeError(f"{Path(dmg).name} holds version {new_ver}, not {version}")
            macmove.install(found[0], app.parent, app.name)
        finally:
            detach(mount)


def relaunch_argv(app, argv):
    """argv (sys.executable first, as server.restart_argv) re-pointed at the
    Python of the bundle at app, and the environment to run it with."""
    contents = Path(app) / "Contents" / "Resources"
    py = str(contents / "python" / "bin" / "python3")
    env = dict(os.environ, PYTHONPATH=str(contents / "app"), PYTHONDONTWRITEBYTECODE="1")
    return [py, *argv[1:]], env


class Job:
    """One update at a time: state is downloading, installing, restarting,
    installed (no restart possible: reopen the app by hand) or failed."""

    def __init__(self, rel, app, restart_argv):
        self.rel, self.app, self.restart_argv = rel, Path(app), restart_argv
        self.state, self.done, self.total, self.error = "downloading", 0, 0, ""
        self.version = rel.get("version", "")

    def view(self):
        return {"state": self.state, "done": self.done, "total": self.total,
                "error": self.error, "version": self.version, "path": str(self.app)}

    def _progress(self, done, total):
        self.done, self.total = done, total

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()
        return self

    def run(self):
        try:
            with tempfile.TemporaryDirectory(prefix="autodiann-update-") as d:
                dmg = download(self.rel, d, self._progress)
                self.state = "installing"
                install_dmg(dmg, self.app, self.version)
        except subprocess.CalledProcessError as e:
            self.state = "failed"
            self.error = f"{e.cmd[0]}: {(e.stderr or b'').decode(errors='replace').strip() or e}"
            return
        except Exception as e:  # noqa: BLE001 - shown in the page
            self.state, self.error = "failed", str(e)
            return
        if not self.restart_argv:
            self.state = "installed"
            return
        self.state = "restarting"
        time.sleep(1.5)  # let the page see it
        argv, env = relaunch_argv(self.app, self.restart_argv)
        print(f"\nUpdated to {self.version}; restarting from {self.app}…", flush=True)
        os.execve(argv[0], argv, env)
