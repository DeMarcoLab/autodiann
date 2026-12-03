"""Login prompts in the page (askpass.py): the prompt queue, the helper as
ssh runs it, and a whole browser login over the session transport with a
fake ssh that asks for a password through $SSH_ASKPASS."""

import json
import os
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from autodiann_ui import askpass
from autodiann_ui.server import App, make_server
from autodiann_ui.session import ShellSession
from autodiann_ui.store import Store

# Stands in for ssh: BatchMode fails like a password-only host; otherwise
# asks for the password through askpass (as ssh does with no tty) and, if
# right, becomes the remote shell.
FAKE_SSH = """#!/bin/bash
for a in "$@"; do [ "$a" = BatchMode=yes ] && { echo "Permission denied" >&2; exit 255; }; done
[ "$SSH_ASKPASS_REQUIRE" = force ] || { echo "no askpass" >&2; exit 255; }
pw=$("$SSH_ASKPASS" "user@cluster's password: ") || exit 255
[ "$pw" = hunter2 ] || { echo "Permission denied" >&2; exit 255; }
code=$("$SSH_ASKPASS" "Passcode or option (1-3): ") || exit 255
[ "$code" = 1 ] || exit 255
exec bash
"""


class PromptsTest(unittest.TestCase):
    def test_answer_wakes_waiter(self):
        p = askpass.Prompts()
        pid = p.add("Password:")
        self.assertEqual(p.pending()["kind"], "secret")
        threading.Timer(0.2, lambda: p.answer(pid, "s3cret")).start()
        self.assertEqual(p.wait(pid, timeout=5), {"state": "answered", "answer": "s3cret"})
        self.assertIsNone(p.pending())
        self.assertEqual(p.wait(pid, timeout=0.1)["state"], "cancelled")  # forgotten

    def test_kinds_and_cancel(self):
        p = askpass.Prompts()
        pid = p.add("Are you sure you want to continue connecting (yes/no/[fingerprint])?")
        self.assertEqual(p.pending()["kind"], "yesno")
        p.cancel_all()
        self.assertEqual(p.wait(pid, timeout=1)["state"], "cancelled")
        with self.assertRaises(KeyError):
            p.answer("nope", "x")

    def test_timeout(self):
        p = askpass.Prompts()
        pid = p.add("Password:")
        p._items[pid]["created"] -= askpass.PROMPT_TIMEOUT + 1
        self.assertIsNone(p.pending())
        self.assertEqual(p.wait(pid, timeout=1)["state"], "cancelled")

    def test_wait_times_out_pending(self):
        p = askpass.Prompts()
        pid = p.add("Password:")
        self.assertEqual(p.wait(pid, timeout=0.2)["state"], "pending")


class BrowserLoginTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="adui-askpass-"))
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        ssh = bin_dir / "ssh"
        ssh.write_text(FAKE_SSH)
        ssh.chmod(ssh.stat().st_mode | stat.S_IEXEC)
        self.old_path = os.environ["PATH"]
        os.environ["PATH"] = f"{bin_dir}:{self.old_path}"
        self.store = Store(self.tmp / "state.json")
        self.store.put_profile({"name": "c", "target": "user@cluster",
                                "autodiann_dir": "/nonexistent"})
        self.app = App(self.store, connection_factory=ShellSession)
        self.server = make_server(self.app, 0)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        askpass.configure(f"http://127.0.0.1:{self.port}", self.store.data["token"],
                          gui=True, directory=self.tmp)

    def tearDown(self):
        askpass.configure("", "")
        self.server.shutdown()
        self.server.server_close()
        self.app.close()
        os.environ["PATH"] = self.old_path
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

    def wait_prompt(self, timeout=20):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            _, c = self.api("GET", "/api/connection")
            if c.get("prompt"):
                return c
            time.sleep(0.1)
        self.fail(f"no prompt (connection: {c})")

    def test_helper_prints_answer(self):
        env = askpass.ssh_env()
        proc = subprocess.Popen([env["SSH_ASKPASS"], "Password:"], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        end = time.monotonic() + 20
        while not self.app.prompts.pending() and time.monotonic() < end:
            time.sleep(0.05)
        p = self.app.prompts.pending()
        self.assertEqual(p["text"], "Password:")
        self.assertEqual(self.api("POST", f"/api/askpass/{p['id']}/answer",
                                  {"answer": "pa ss"})[0], 200)
        out, err = proc.communicate(timeout=20)
        self.assertEqual((proc.returncode, out), (0, b"pa ss\n"), err)

    def test_helper_cancel(self):
        env = askpass.ssh_env()
        proc = subprocess.Popen([env["SSH_ASKPASS"], "Password:"], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        end = time.monotonic() + 20
        while not self.app.prompts.pending() and time.monotonic() < end:
            time.sleep(0.05)
        self.api("POST", f"/api/askpass/{self.app.prompts.pending()['id']}/answer",
                 {"cancel": True})
        out, _ = proc.communicate(timeout=20)
        self.assertEqual((proc.returncode, out), (1, b""))

    def test_login_through_page(self):
        _, c = self.api("POST", "/api/connect")
        self.assertEqual(c["status"], "connecting")
        self.assertTrue(c["browser_login"])
        c = self.wait_prompt()
        self.assertIn("password", c["prompt"]["text"])
        self.api("POST", f"/api/askpass/{c['prompt']['id']}/answer", {"answer": "hunter2"})
        # The two-factor prompt follows.
        end = time.monotonic() + 20
        while time.monotonic() < end:
            c = self.wait_prompt()
            if "Passcode" in c["prompt"]["text"]:
                break
            time.sleep(0.1)
        self.api("POST", f"/api/askpass/{c['prompt']['id']}/answer", {"answer": "1"})
        end = time.monotonic() + 20
        while time.monotonic() < end:
            _, c = self.api("GET", "/api/connection")
            if c["status"] != "connecting":
                break
            time.sleep(0.1)
        self.assertEqual(c["status"], "connected", c)
        self.assertIsNone(c["prompt"])
        rc, out, _ = self.app.conn().run("printf '__ADUI_BEGIN__\\n'; echo hi")
        self.assertEqual((rc, out), (0, b"hi\n"))

    def test_wrong_password_fails(self):
        self.api("POST", "/api/connect")
        c = self.wait_prompt()
        self.api("POST", f"/api/askpass/{c['prompt']['id']}/answer", {"answer": "wrong"})
        end = time.monotonic() + 20
        while time.monotonic() < end:
            _, c = self.api("GET", "/api/connection")
            if c["status"] != "connecting":
                break
            time.sleep(0.1)
        self.assertEqual(c["status"], "disconnected")
        self.assertIn("Permission denied", c["message"])

    def test_quit_and_ping(self):
        self.assertEqual(self.api("GET", "/api/ping")[1]["app"], "autodiann-ui")
        self.assertEqual(self.api("POST", "/api/quit")[0], 400)  # no quit hook here
        stopped = threading.Event()
        self.app.quit = stopped.set
        self.assertEqual(self.api("POST", "/api/quit")[0], 200)
        self.assertTrue(stopped.wait(5))


if __name__ == "__main__":
    unittest.main()
