"""Installing the server bundle: build it, upload it (chunked, resumed,
checked), run its install.sh, and point the profile at it, against the local
shell with a stub micromamba."""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request
from pathlib import Path

from autodiann_ui import provision
from autodiann_ui.server import App, make_server
from autodiann_ui.ssh import LocalShell
from autodiann_ui.store import Store

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "packaging" / "server"))
import build_server  # noqa: E402

STUB_MAMBA = """#!/bin/bash
# "create -y -p DIR -f SPEC": a fake env with the files the UI checks for.
# Like micromamba, refuse a CONDARC that does not exist.
if [ -n "$CONDARC" ] && [ ! -f "$CONDARC" ]; then echo "no $CONDARC" >&2; exit 1; fi
if [ "$1" = create ]; then
    while [ $# -gt 0 ]; do [ "$1" = -p ] && d=$2; shift; done
    mkdir -p "$d/bin" "$d/lib/R/library/limpa"
    printf '#!/bin/sh\\n' > "$d/bin/python"; cp "$d/bin/python" "$d/bin/Rscript"
    chmod +x "$d/bin/python" "$d/bin/Rscript"
fi
"""


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=cwd,
                   check=True, capture_output=True)


def make_bundle(tmp):
    """A server bundle (version 9.9.9, a stand-in proteomeio) in tmp/bundle,
    and the install.sh environment using a stub micromamba."""
    pio = tmp / "proteomeio"
    pio.mkdir()
    (pio / "process.py").write_text("print('pio')\n")
    (pio / "options.py").write_text("\n")
    git(pio, "init", "-q")
    git(pio, "add", ".")
    git(pio, "commit", "-qm", "x")
    tarball, _ = build_server.build(tmp / "bundle", str(pio), version="9.9.9")
    mamba = tmp / "micromamba"
    mamba.write_text(STUB_MAMBA)
    mamba.chmod(mamba.stat().st_mode | stat.S_IEXEC)
    return tmp / "bundle", tarball, {"AUTODIANN_MICROMAMBA": str(mamba)}


class ProvisionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="adui-provision-"))
        cls.bundle_dir, cls.tarball, cls.env = make_bundle(cls.tmp)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def wait_done(self, conn, prefix, timeout=60):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            st = provision.status(conn, prefix)
            if st["status"] and st["status"]["state"] != "running":
                return st
            time.sleep(0.2)
        self.fail(f"install did not finish: {st}")

    def test_bundle_contents(self):
        b = provision.bundled(self.bundle_dir)
        self.assertEqual(b["version"], "9.9.9")
        self.assertEqual(b["top"], "autodiann-server-9.9.9")
        import tarfile
        with tarfile.open(self.tarball) as t:
            names = set(t.getnames())
        top = b["top"]
        for f in ("install.sh", "manifest.json", "autodiann/autodiann.sh",
                  "autodiann/conf_schema.py", "proteomeio/process.py", "envs/omics.yml",
                  "envs/alphaviz.yml"):
            self.assertIn(f"{top}/{f}", names)
        self.assertFalse(any("/ui/" in n or "/packaging/" in n for n in names))

    def test_upload_resumes_and_checks(self):
        conn = LocalShell()
        dest = self.tmp / "up" / "x.tgz"
        dest.parent.mkdir(exist_ok=True)
        data = self.tarball.read_bytes()
        Path(f"{dest}.part").write_bytes(data[:1000])
        seen = []
        provision.upload(conn, self.tarball, str(dest), lambda s, t: seen.append(s), chunk=40000)
        self.assertEqual(seen[0], 1000)
        self.assertEqual(dest.read_bytes(), data)
        self.assertFalse(Path(f"{dest}.part").exists())
        # Already there: nothing sent.
        seen.clear()
        provision.upload(conn, self.tarball, str(dest), lambda s, t: seen.append(s))
        self.assertEqual(seen, [len(data)])
        # A corrupt partial copy is detected.
        Path(f"{dest}.part").write_bytes(b"x" * 1000)
        dest.unlink()
        with self.assertRaises(RuntimeError):
            provision.upload(conn, self.tarball, str(dest), chunk=40000)

    def test_install_upgrade_keeps_previous(self):
        conn = LocalShell()
        b = provision.bundled(self.bundle_dir)
        prefix = provision.install(conn, str(self.tmp / "srv"), b, env=self.env)
        st = self.wait_done(conn, prefix)
        self.assertEqual(st["status"]["state"], "done", st["log"])
        self.assertEqual(st["installed"]["version"], "9.9.9")
        f = provision.profile_fields(prefix)
        self.assertTrue(Path(f["autodiann_dir"], "autodiann.sh").is_file())
        self.assertTrue(Path(f["proteomeio_dir"], "process.py").is_file())
        self.assertTrue(Path(f["omics_env"], "bin", "python").is_file())
        self.assertEqual(provision.prefix_of(f["autodiann_dir"]), prefix)
        # Reinstalling the same bundle keeps the envs (spec unchanged).
        env_dir = os.path.realpath(f["omics_env"])
        Path(f["autodiann_dir"], "smtp_password").write_text("pw")
        provision.install(conn, prefix, b, env=self.env)
        st = self.wait_done(conn, prefix)
        self.assertEqual(st["status"]["state"], "done", st["log"])
        self.assertIn("env omics is up to date", st["log"])
        self.assertEqual(os.path.realpath(f["omics_env"]), env_dir)

    def test_install_as_slurm_job(self):
        stubs = self.tmp / "slurm-stubs"
        stubs.mkdir(exist_ok=True)
        # sbatch runs the --wrap command in the background as "job 4242";
        # squeue lists it while that process is alive.
        (stubs / "sbatch").write_text('''#!/bin/bash
echo "$@" > "$STUB_DIR/sbatch.args"
for a in "$@"; do case "$a" in --wrap=*) w=${a#--wrap=} ;; --output=*) o=${a#--output=} ;; esac; done
bash -c "$w" > "$o" 2>&1 < /dev/null &
echo $! > "$STUB_DIR/job.pid"
echo "4242;cluster"
''')
        (stubs / "squeue").write_text('''#!/bin/bash
kill -0 "$(cat "$STUB_DIR/job.pid")" 2>/dev/null && echo RUNNING
exit 0
''')
        for f in ("sbatch", "squeue"):
            (stubs / f).chmod(0o755)
        env = {"PATH": f"{stubs}:{os.environ['PATH']}", "STUB_DIR": str(stubs)}
        with mock.patch.dict(os.environ, env):
            conn = LocalShell()
            b = provision.bundled(self.bundle_dir)
            with self.assertRaises(ValueError):
                provision.install(conn, str(self.tmp / "sl"), b, slurm={"mem": "lots"})
            prefix = provision.install(conn, str(self.tmp / "sl"), b, env=self.env,
                                       slurm={"partition": "short", "time": "1:00:00"})
            args = (stubs / "sbatch.args").read_text()
            for a in ("--partition=short", "--time=1:00:00", "--mem=16G", "--cpus-per-task=4"):
                self.assertIn(a, args)
            st = self.wait_done(conn, prefix)
            self.assertEqual(st["status"]["state"], "done", st["log"])
            self.assertEqual(st["slurm"]["job"], "4242")
            self.assertEqual(st["installed"]["version"], "9.9.9")
            # A job that ended without finishing is reported as failed.
            Path(prefix, "install_status.json").write_text(
                '{"state": "running", "step": "Building", "pid": 1}\n')
            st = provision.status(conn, prefix)
            self.assertEqual(st["status"]["state"], "failed")
            self.assertIn("Slurm job 4242 ended", st["status"]["step"])
            # A login-node install afterwards forgets the job.
            provision.install(conn, prefix, b, env=self.env)
            st = self.wait_done(conn, prefix)
            self.assertEqual(st["status"]["state"], "done", st["log"])
            self.assertIsNone(st["slurm"])

    def test_failed_install_reports(self):
        conn = LocalShell()
        b = provision.bundled(self.bundle_dir)
        prefix = provision.install(conn, str(self.tmp / "bad"), b,
                                   env={"AUTODIANN_MICROMAMBA": "/bin/false"})
        st = self.wait_done(conn, prefix)
        self.assertEqual(st["status"]["state"], "failed")
        self.assertIn("creating the omics env failed", st["log"])
        self.assertIsNone(st["installed"])


class ProvisionApiTest(unittest.TestCase):
    """The Settings flow: install through the API, then use it."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="adui-provapi-"))
        self.old = dict(os.environ)
        os.environ["AUTODIANN_UI_TESTING"] = "1"
        self.bundle_dir, _, self.env = make_bundle(self.tmp)
        self._bundle_dir = provision.BUNDLE_DIR
        provision.BUNDLE_DIR = self.bundle_dir
        self.store = Store(self.tmp / "state.json")
        self.store.put_profile({"name": "c", "target": "localhost",
                                "autodiann_dir": "~/nowhere"})
        self.app = App(self.store, connection_factory=LocalShell)
        self.server = make_server(self.app, 0)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.app.close()
        os.environ.clear()
        os.environ.update(self.old)
        provision.BUNDLE_DIR = self._bundle_dir
        shutil.rmtree(self.tmp, ignore_errors=True)

    def api(self, method, path, body=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"X-Token": self.store.data["token"], "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_install_and_apply(self):
        prefix = str(self.tmp / "srv")
        code, st = self.api("POST", "/api/server-install", {"prefix": prefix, "env": self.env})
        self.assertEqual(code, 200, st)
        self.assertEqual(st["bundled"]["version"], "9.9.9")
        end = time.monotonic() + 60
        while time.monotonic() < end:
            _, st = self.api("GET", f"/api/server-install?prefix={prefix}")
            rs = (st.get("remote") or {}).get("status") or {}
            if st["job"]["phase"] == "error" or rs.get("state") in ("done", "failed"):
                break
            time.sleep(0.2)
        self.assertEqual(rs.get("state"), "done", st)
        code, state = self.api("POST", "/api/server-install/apply",
                               {"prefix": st["remote"]["prefix"]})
        self.assertEqual(code, 200, state)
        p = self.store.profile("c")
        self.assertEqual(p["autodiann_dir"], f"{st['remote']['prefix']}/current/autodiann")
        self.assertEqual(p["omics_env"], f"{st['remote']['prefix']}/envs/omics")
        # The connection check now finds autodiann there.
        _, chk = self.api("POST", "/api/check")
        self.assertFalse([x for x in chk["problems"] if "autodiann.sh" in x], chk)
        # Updates shows the installed server instead of git checkouts.
        _, up = self.api("GET", "/api/update")
        self.assertEqual(up["server"]["installed"], "9.9.9")
        self.assertNotIn("autodiann", up)

    def test_default_autodiann_dir(self):
        code, st = self.api("POST", "/api/profiles", {"name": "d", "target": "h"})
        self.assertEqual(code, 200, st)
        self.assertEqual(self.store.profile("d")["autodiann_dir"],
                         "~/autodiann-server/current/autodiann")
        # proteomeio and the envs are the ones installed beside it.
        p = self.store.profile("d")
        self.assertEqual(p["proteomeio_dir"], "~/autodiann-server/current/proteomeio")
        self.assertEqual(p["omics_env"], "~/autodiann-server/envs/omics")
        self.assertEqual(p["inspect_env"], "~/autodiann-server/envs/alphaviz")
        # Own checkouts are kept.
        self.api("POST", "/api/profiles", {"name": "e", "target": "h", "autodiann_dir": "/src/autodiann",
                                           "proteomeio_dir": "/src/proteomeio"})
        p = self.store.profile("e")
        self.assertEqual((p["proteomeio_dir"], p["omics_env"]), ("/src/proteomeio", "omics"))

    def test_local_install_is_used(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        (d / "current" / "proteomeio").mkdir(parents=True)
        (d / "current" / "proteomeio" / "process.py").write_text("")
        (d / "current" / "manifest.json").write_text('{"version": "1.2.3"}')
        self.assertEqual(provision.local_installed(str(d)), {"prefix": str(d), "version": "1.2.3"})
        self.assertIsNone(provision.local_installed(str(d / "nope")))
        with mock.patch.object(provision, "LOCAL_PREFIX", str(d)), \
                mock.patch.object(provision.local_installed, "__defaults__", (str(d),)):
            self.api("POST", "/api/profiles", {"name": "f", "target": "h", "local_env": "omics"})
            p = self.store.profile("f")
            self.assertEqual(p["local_proteomeio_dir"], f"{d}/current/proteomeio")
            self.assertEqual(p["local_env"], f"{d}/envs/omics")
            _, st = self.api("GET", "/api/state")
            self.assertEqual(st["local_install"]["version"], "1.2.3")


if __name__ == "__main__":
    unittest.main()
