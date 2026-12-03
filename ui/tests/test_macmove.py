import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from autodiann_ui import macmove


def fake_app(root, marker="new"):
    app = Path(root) / "Autodiann.app"
    (app / "Contents" / "Resources").mkdir(parents=True)
    (app / "Contents" / "marker").write_text(marker)
    return app


class MacMoveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        env = mock.patch.dict(os.environ, {"AUTODIANN_UI_MOVE": "yes"})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_original_path_untranslocated(self):
        p = Path("/Volumes/Autodiann 0.2.0/Autodiann.app")
        self.assertEqual(macmove.original_path(p), p)

    def test_disk_image_of(self):
        with mock.patch.object(macmove, "image_mounts", return_value=["/Volumes/Autodiann 1"]):
            self.assertEqual(macmove.disk_image_of("/Volumes/Autodiann 1/Autodiann.app"),
                             "/Volumes/Autodiann 1")
            self.assertIsNone(macmove.disk_image_of("/Volumes/Autodiann 10/Autodiann.app"))
            self.assertIsNone(macmove.disk_image_of("/Applications/Autodiann.app"))

    def test_not_in_image_carries_on(self):
        app = fake_app(self.root)
        with mock.patch.object(macmove, "image_mounts", return_value=[]):
            self.assertFalse(macmove.maybe_move(app))

    def test_declined(self):
        app = fake_app(self.root / "vol")
        os.environ["AUTODIANN_UI_MOVE"] = "no"
        with mock.patch.object(macmove, "image_mounts", return_value=[str(self.root / "vol")]), \
                mock.patch.object(macmove, "install") as install:
            self.assertFalse(macmove.maybe_move(app))
        install.assert_not_called()

    @unittest.skipUnless(sys.platform == "darwin", "uses ditto")
    def test_moves_replaces_and_ejects(self):
        app = fake_app(self.root / "vol")
        dest = self.root / "Applications"
        fake_app(dest, marker="old")
        calls = []
        orig_run = macmove.subprocess.run

        def run_no_open(cmd, *a, **k):
            if cmd[0] == "open":
                calls.append(("open", cmd[-1]))
                return None
            return orig_run(cmd, *a, **k)
        with mock.patch.object(macmove, "image_mounts", return_value=[str(self.root / "vol")]), \
                mock.patch.object(macmove, "destination", return_value=dest), \
                mock.patch.object(macmove, "quit_running"), \
                mock.patch.object(macmove, "eject_later", lambda m, p: calls.append(("eject", m))), \
                mock.patch.object(macmove.subprocess, "run", run_no_open):
            self.assertTrue(macmove.maybe_move(app))
        self.assertEqual((dest / "Autodiann.app" / "Contents" / "marker").read_text(), "new")
        self.assertEqual(sorted(p.name for p in dest.iterdir()), ["Autodiann.app"])
        self.assertEqual(calls, [("open", str(dest / "Autodiann.app")),
                                 ("eject", str(self.root / "vol"))])

    def test_main_never_fails(self):
        with mock.patch.object(macmove, "maybe_move", side_effect=RuntimeError("boom")), \
                mock.patch.object(macmove.sys, "platform", "darwin"):
            self.assertEqual(macmove.main(["/x/Autodiann.app"]), 0)
        with mock.patch.object(macmove, "maybe_move", return_value=True), \
                mock.patch.object(macmove.sys, "platform", "darwin"):
            self.assertEqual(macmove.main(["/x/Autodiann.app"]), macmove.MOVED)


if __name__ == "__main__":
    unittest.main()
