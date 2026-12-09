"""Tests for the macOS in-app update (macupdate.py).

Run from ui/:  python3 -m unittest tests.test_macupdate -v
"""

import hashlib
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from autodiann_ui import macupdate


def fake_app(root, version, marker, bundle_id="org.demarcolab.autodiann"):
    app = Path(root) / "Autodiann.app"
    py = app / "Contents" / "Resources" / "python" / "bin"
    py.mkdir(parents=True)
    (py / "python3").write_text("")
    with open(app / "Contents" / "Info.plist", "wb") as f:
        plistlib.dump({"CFBundleShortVersionString": version, "CFBundleIdentifier": bundle_id}, f)
    (app / "Contents" / "marker").write_text(marker)
    return app


class MacUpdateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_bundle_path(self):
        app = fake_app(self.root / "Applications", "0.1.0", "old")
        exe = app / "Contents" / "Resources" / "python" / "bin" / "python3"
        self.assertEqual(macupdate.bundle_path(exe), app)
        self.assertIsNone(macupdate.bundle_path(self.root / "bin" / "python3"))

    def test_where(self):
        app = fake_app(self.root / "Applications", "0.1.0", "old")
        exe = app / "Contents" / "Resources" / "python" / "bin" / "python3"
        with mock.patch.object(macupdate.sys, "platform", "darwin"), \
                mock.patch.object(macupdate.macmove, "image_mounts", return_value=[]):
            self.assertEqual(macupdate.where(exe), {"path": str(app), "reason": ""})
            self.assertIn("not running", macupdate.where(self.root / "python3")["reason"])
        with mock.patch.object(macupdate.sys, "platform", "darwin"), \
                mock.patch.object(macupdate.macmove, "image_mounts",
                                  return_value=[str(self.root / "Applications")]):
            self.assertIn("disk image", macupdate.where(exe)["reason"])
        with mock.patch.object(macupdate.sys, "platform", "linux"):
            self.assertEqual(macupdate.where(exe)["reason"], "not macOS")

    def _rel(self):
        return {"tag": "v0.2.0", "version": "0.2.0",
                "asset": {"name": "A.dmg", "url": "https://dl/A.dmg", "sha256_url": "https://dl/A.dmg.sha256"}}

    def test_download_checks_checksum(self):
        data = b"disk image"

        def fetch(url, dest, progress=None, timeout=60):
            if url.endswith(".sha256"):
                Path(dest).write_text(f"{digest}  A.dmg\n")
            else:
                Path(dest).write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        with mock.patch.object(macupdate, "_fetch", fetch):
            self.assertEqual(macupdate.download(self._rel(), self.root).read_bytes(), data)
        digest = "0" * 64
        with mock.patch.object(macupdate, "_fetch", fetch):
            with self.assertRaisesRegex(RuntimeError, "checksum"):
                macupdate.download(self._rel(), self.root)

    def test_relaunch_argv(self):
        argv, env = macupdate.relaunch_argv("/Applications/Autodiann.app",
                                            ["/old/python3", "-m", "autodiann_ui", "--port", "8765"])
        self.assertEqual(argv, ["/Applications/Autodiann.app/Contents/Resources/python/bin/python3",
                                "-m", "autodiann_ui", "--port", "8765"])
        self.assertEqual(env["PYTHONPATH"], "/Applications/Autodiann.app/Contents/Resources/app")

    @unittest.skipUnless(sys.platform == "darwin", "uses hdiutil and ditto")
    def test_install_dmg(self):
        dest = self.root / "Applications"
        old = fake_app(dest, "0.1.0", "old")
        src = self.root / "src"
        fake_app(src, "0.2.0", "new")
        dmg = self.root / "A.dmg"
        subprocess.run(["hdiutil", "create", "-quiet", "-fs", "HFS+", "-srcfolder", str(src),
                        "-volname", "A", str(dmg)], check=True)
        with self.assertRaisesRegex(RuntimeError, "version 0.2.0, not 0.3.0"):
            macupdate.install_dmg(dmg, old, "0.3.0")
        self.assertEqual((old / "Contents" / "marker").read_text(), "old")
        macupdate.install_dmg(dmg, old, "0.2.0")
        self.assertEqual((old / "Contents" / "marker").read_text(), "new")
        self.assertEqual(sorted(p.name for p in dest.iterdir()), ["Autodiann.app"])
        r = subprocess.run(["xattr", "-p", "com.apple.quarantine", str(old)], capture_output=True)
        self.assertNotEqual(r.returncode, 0)

    def test_job_failure_is_reported(self):
        app = fake_app(self.root / "Applications", "0.1.0", "old")
        with mock.patch.object(macupdate, "download", side_effect=RuntimeError("no network")):
            job = macupdate.Job(self._rel(), app, None)
            job.run()
        self.assertEqual(job.view()["state"], "failed")
        self.assertEqual(job.view()["error"], "no network")

    def test_job_without_restart(self):
        app = fake_app(self.root / "Applications", "0.1.0", "old")
        with mock.patch.object(macupdate, "download", return_value=self.root / "A.dmg"), \
                mock.patch.object(macupdate, "install_dmg") as inst, \
                mock.patch.object(macupdate.os, "execve") as ex:
            job = macupdate.Job(self._rel(), app, None)
            job.run()
        inst.assert_called_once()
        ex.assert_not_called()
        self.assertEqual(job.state, "installed")


if __name__ == "__main__":
    unittest.main()
