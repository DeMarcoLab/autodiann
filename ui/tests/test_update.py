"""Tests for Settings > Updates: git status / fast-forward pull of checkouts.

Uses throwaway repositories (a bare "GitHub" plus clones) and the local shell
in place of SSH. Run from ui/:  python3 -m unittest tests.test_update -v
"""

import shutil
import subprocess
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from autodiann_ui import server, update
from autodiann_ui.ssh import LocalShell
from autodiann_ui.store import Store


def git(cwd, *args):
    r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
                        "-c", "init.defaultBranch=main", *args], cwd=cwd,
                       capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(r.stderr)
    return r.stdout.strip()


def commit(repo, name, text, msg):
    (Path(repo) / name).write_text(text)
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", msg)


class UpdateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="adui-update-"))
        self.origin = self.tmp / "origin.git"
        git(self.tmp, "init", "-q", "--bare", str(self.origin))
        seed = self.tmp / "seed"
        git(self.tmp, "clone", "-q", str(self.origin), str(seed))
        commit(seed, "a.txt", "1\n", "first")
        git(seed, "push", "-q", "origin", "HEAD:main")
        self.seed = seed
        self.clones = {}
        for name in ("autodiann", "proteomeio", "local"):
            d = self.tmp / name
            git(self.tmp, "clone", "-q", str(self.origin), str(d))
            self.clones[name] = d
        self.sh = LocalShell()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def upstream_commit(self, name="b.txt", text="2\n", msg="second"):
        commit(self.seed, name, text, msg)
        git(self.seed, "push", "-q", "origin", "HEAD:main")

    def test_up_to_date(self):
        r = update.check(self.sh, self.clones["autodiann"], "fetch")
        self.assertEqual(r["error"], "")
        self.assertEqual((r["ahead"], r["behind"]), (0, 0))
        self.assertEqual(r["head"]["subject"], "first")
        self.assertEqual(r["branch"], "main")

    def test_status_without_fetch_does_not_see_new_commits(self):
        self.upstream_commit()
        self.assertEqual(update.check(self.sh, self.clones["autodiann"])["behind"], 0)
        r = update.check(self.sh, self.clones["autodiann"], "fetch")
        self.assertEqual(r["behind"], 1)
        self.assertEqual([c["subject"] for c in r["incoming"]], ["second"])
        self.assertEqual(r["changed"], ["b.txt"])

    def test_pull_fast_forwards(self):
        self.upstream_commit("requirements.txt", "x\n", "deps")
        r = update.check(self.sh, self.clones["autodiann"], "fetch")
        self.assertEqual(r["deps_changed"], ["requirements.txt"])
        r = update.check(self.sh, self.clones["autodiann"], "pull")
        self.assertTrue(r["pull"]["ok"], r["pull"])
        self.assertEqual((r["ahead"], r["behind"]), (0, 0))
        self.assertEqual(r["head"]["subject"], "deps")

    def test_pull_refuses_conflicting_local_edit(self):
        self.upstream_commit("a.txt", "upstream\n", "change a")
        (self.clones["autodiann"] / "a.txt").write_text("local edit\n")
        r = update.check(self.sh, self.clones["autodiann"], "pull")
        self.assertFalse(r["pull"]["ok"])
        self.assertIn("a.txt", r["pull"]["output"])
        self.assertEqual(r["dirty"], ["a.txt"])
        self.assertEqual((self.clones["autodiann"] / "a.txt").read_text(), "local edit\n")

    def test_pull_refuses_diverged(self):
        self.upstream_commit()
        commit(self.clones["autodiann"], "c.txt", "local\n", "local work")
        r = update.check(self.sh, self.clones["autodiann"], "pull")
        self.assertFalse(r["pull"]["ok"])
        self.assertEqual((r["ahead"], r["behind"]), (1, 1))

    def test_not_a_checkout(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        self.assertIn("not a git checkout", update.check(self.sh, plain)["error"])
        self.assertIn("no such directory", update.check(self.sh, self.tmp / "nope")["error"])

    def test_no_upstream(self):
        git(self.clones["autodiann"], "checkout", "-q", "-b", "topic")
        self.assertIn("no upstream", update.check(self.sh, self.clones["autodiann"])["error"])

    def test_routes(self):
        store = Store(self.tmp / "state.json")
        store.put_profile({"name": "test", "target": "localhost",
                           "autodiann_dir": str(self.clones["autodiann"]),
                           "proteomeio_dir": str(self.clones["proteomeio"])})
        app = server.App(store, connection_factory=LocalShell)
        old = update.LOCAL_DIR
        update.LOCAL_DIR = self.clones["local"]
        try:
            self.upstream_commit()
            st = server.update_status(app, {}, {"fetch": ["1"]})
            for t in ("autodiann", "proteomeio", "local"):
                self.assertEqual(st[t]["behind"], 1, t)
            self.assertEqual(st["active"], {"runs": 0, "analyses": 0})
            app._pio_specs["x"] = 1
            r = server.update_pull(app, {"targets": ["autodiann", "proteomeio"]}, {})
            self.assertTrue(r["autodiann"]["pull"]["ok"])
            self.assertTrue(r["proteomeio"]["pull"]["ok"])
            self.assertNotIn("local", r)
            self.assertEqual(app._pio_specs, {})
            self.assertEqual(update.check(self.sh, self.clones["local"])["behind"], 1)
            with self.assertRaises(ValueError):
                server.update_pull(app, {"targets": ["bogus"]}, {})
        finally:
            update.LOCAL_DIR = old
            app.close()


if __name__ == "__main__":
    unittest.main()


class ReleaseTest(unittest.TestCase):
    REL = {"tag_name": "v0.3.0", "published_at": "2026-12-01T00:00:00Z",
           "html_url": "https://github.com/x/y/releases/tag/v0.3.0", "body": "notes",
           "assets": [{"name": f"Autodiann-0.3.0{s}", "browser_download_url": f"https://dl/{s}"}
                      for s in ("-macos-arm64.dmg", "-macos-x86_64.dmg",
                                "-windows-x64-setup.exe", "-linux-x86_64.tar.gz",
                                "-macos-arm64.dmg.sha256")]}

    def test_asset_suffix(self):
        self.assertEqual(update.asset_suffix("Darwin", "arm64"), "-macos-arm64.dmg")
        self.assertEqual(update.asset_suffix("Darwin", "x86_64"), "-macos-x86_64.dmg")
        self.assertEqual(update.asset_suffix("Windows", "AMD64"), "-windows-x64-setup.exe")
        self.assertEqual(update.asset_suffix("Linux", "x86_64"), "-linux-x86_64.tar.gz")
        self.assertEqual(update.asset_suffix("Linux", "aarch64"), "")

    def test_latest_release(self):
        r = update.latest_release(fetch=lambda t: self.REL)
        self.assertEqual((r["version"], r["tag"], r["error"]), ("0.3.0", "v0.3.0", ""))
        if update.asset_suffix():
            self.assertTrue(r["asset"]["name"].endswith(update.asset_suffix()))
        with mock.patch.object(update, "asset_suffix", return_value="-macos-arm64.dmg"):
            r = update.latest_release(fetch=lambda t: self.REL)
        self.assertEqual(r["asset"], {"name": "Autodiann-0.3.0-macos-arm64.dmg",
                                      "url": "https://dl/-macos-arm64.dmg",
                                      "sha256_url": "https://dl/-macos-arm64.dmg.sha256"})

    def test_error_is_reported(self):
        def fail(t):
            raise RuntimeError("could not reach GitHub: offline")
        r = update.latest_release(fetch=fail)
        self.assertEqual(r["error"], "could not reach GitHub: offline")
        self.assertEqual(r["url"], update.RELEASES_URL)
