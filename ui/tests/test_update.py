"""Tests for Settings > Updates: git status / fast-forward pull of checkouts.

Uses throwaway repositories (a bare "GitHub" plus clones) and the local shell
in place of SSH. Run from ui/:  python3 -m unittest tests.test_update -v
"""

import shutil
import subprocess
import tempfile
import unittest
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
