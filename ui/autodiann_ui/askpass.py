"""SSH login prompts in the browser.

When autodiann-ui runs without a terminal (started from its app icon), ssh
cannot ask for a password or two-factor code on a tty. Instead it runs this
file as its SSH_ASKPASS program, once per prompt: the prompt is posted to the
local server, shown in the page as a dialog, and the answer typed there is
printed for ssh to read.

This module has two halves:
- the server side (Prompts, configure, ssh_env), used by the transports and
  server.py;
- the helper (main), run by ssh as `python askpass.py "<prompt>"` through a
  small launcher script, using only the standard library. It reaches the
  server through AUTODIANN_UI_URL and AUTODIANN_UI_TOKEN in its environment,
  which only ssh processes started by autodiann-ui have.
"""

import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path

PROMPT_TIMEOUT = 600.0  # unanswered prompts are cancelled after this
WAIT = 25.0  # long-poll interval of the helper


# -- server side ------------------------------------------------------------------

class Prompts:
    """Pending login prompts, answered from the page."""

    def __init__(self):
        self._items = {}
        self._cond = threading.Condition()

    def add(self, text, kind=""):
        if not kind:
            low = text.lower()
            kind = "yesno" if "(yes/no" in low else "secret"
        pid = uuid.uuid4().hex[:12]
        with self._cond:
            self._items[pid] = {"id": pid, "text": text, "kind": kind, "state": "pending",
                                "answer": None, "created": time.monotonic()}
        return pid

    def _expire(self):
        now = time.monotonic()
        for p in self._items.values():
            limit = 60.0 if p["kind"] == "notice" else PROMPT_TIMEOUT
            if p["state"] == "pending" and now - p["created"] > limit:
                p["state"] = "cancelled"
        # Drop finished prompts nobody collected.
        for k in [k for k, p in self._items.items()
                  if p["state"] != "pending" and now - p["created"] > PROMPT_TIMEOUT * 2]:
            del self._items[k]

    def pending(self):
        """The oldest unanswered prompt, for the page (no answer field)."""
        with self._cond:
            self._expire()
            waiting = [p for p in self._items.values() if p["state"] == "pending"]
            if not waiting:
                return None
            p = min(waiting, key=lambda x: x["created"])
            return {"id": p["id"], "text": p["text"], "kind": p["kind"]}

    def answer(self, pid, answer=None, cancel=False):
        with self._cond:
            p = self._items.get(pid)
            if p is None or p["state"] != "pending":
                raise KeyError(pid)
            p["state"] = "cancelled" if cancel else "answered"
            p["answer"] = None if cancel else str(answer or "")
            self._cond.notify_all()

    def wait(self, pid, timeout=WAIT):
        """{state, answer} once answered or cancelled, or state 'pending'
        after timeout. A collected answer is forgotten."""
        end = time.monotonic() + timeout
        with self._cond:
            while True:
                self._expire()
                p = self._items.get(pid)
                if p is None:
                    return {"state": "cancelled", "answer": None}
                if p["state"] != "pending":
                    del self._items[pid]
                    return {"state": p["state"], "answer": p["answer"]}
                left = end - time.monotonic()
                if left <= 0:
                    return {"state": "pending", "answer": None}
                self._cond.wait(min(left, 1.0))

    def cancel_all(self):
        with self._cond:
            for p in self._items.values():
                if p["state"] == "pending":
                    p["state"] = "cancelled"
            self._cond.notify_all()


_config = {"url": "", "token": "", "gui": False, "console": False, "dir": None}


def configure(url, token, gui=False, directory=None):
    """Called once the local server listens. gui: always log in through the
    page, even when started from a terminal. directory: where to write the
    launcher script (default: the settings folder)."""
    _config.update(url=url.rstrip("/"), token=token, gui=gui, console=False,
                   dir=directory)


def use_console():
    """Log in on a console window this process opened (Windows with an
    OpenSSH too old for SSH_ASKPASS_REQUIRE) instead of the page."""
    _config["console"] = True


def _isatty():
    try:
        return bool(sys.stdin) and sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def terminal_ok():
    """Whether ssh can prompt on a terminal or console of this process."""
    return _config["console"] or _isatty()


def use_browser():
    """Whether interactive logins go through the page instead of the tty."""
    if not _config["url"] or _config["console"]:
        return False
    return _config["gui"] or not _isatty()


def ssh_version():
    """(major, minor) of the ssh client, or None."""
    import re
    import subprocess
    try:
        r = subprocess.run(["ssh", "-V"], capture_output=True, text=True, timeout=10,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"OpenSSH\D*(\d+)\.(\d+)", r.stderr + r.stdout)
    return (int(m.group(1)), int(m.group(2))) if m else None


def supported():
    """SSH_ASKPASS_REQUIRE=force needs OpenSSH 8.4 or later."""
    v = ssh_version()
    return v is None or v >= (8, 4)


def launcher():
    """Path of an executable that runs this file's main() with the current
    python (ssh's SSH_ASKPASS takes a program, not a command line)."""
    from .store import config_dir
    d = Path(_config["dir"]) if _config["dir"] else config_dir()
    d.mkdir(parents=True, exist_ok=True)
    me = Path(__file__).resolve()
    py = sys.executable
    if os.name == "nt":
        # Prefer the console-less python so no window flashes up.
        w = Path(py).with_name("pythonw.exe")
        path = d / "askpass.cmd"
        text = f'@"{w if w.is_file() else py}" "{me}" %*\r\n'
    else:
        path = d / "askpass.sh"
        q = lambda s: "'" + str(s).replace("'", "'\\''") + "'"  # noqa: E731
        text = f"#!/bin/sh\nexec {q(py)} {q(me)} \"$@\"\n"
    if not path.is_file() or path.read_text() != text:
        path.write_text(text)
        if os.name != "nt":
            path.chmod(0o700)
    return str(path)


def ssh_env():
    """Environment for an ssh process that should prompt through the page."""
    env = dict(os.environ)
    env.update({
        "SSH_ASKPASS": launcher(),
        "SSH_ASKPASS_REQUIRE": "force",  # OpenSSH 8.4+: use it even with a tty
        "AUTODIANN_UI_URL": _config["url"],
        "AUTODIANN_UI_TOKEN": _config["token"],
    })
    # Older OpenSSH only uses SSH_ASKPASS when DISPLAY is set and there is
    # no controlling terminal.
    env.setdefault("DISPLAY", ":0")
    return env


# -- helper (run by ssh) ------------------------------------------------------------

def _call(method, path, body=None, timeout=WAIT + 10):
    from urllib.request import Request, urlopen
    data = None if body is None else json.dumps(body).encode()
    req = Request(os.environ["AUTODIANN_UI_URL"] + path, data=data, method=method,
                  headers={"X-Token": os.environ["AUTODIANN_UI_TOKEN"],
                           "Content-Type": "application/json",
                           "Host": os.environ["AUTODIANN_UI_URL"].split("//", 1)[-1]})
    with urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    text = argv[0] if argv else "Password:"
    kind = {"confirm": "yesno", "none": "notice"}.get(os.environ.get("SSH_ASKPASS_PROMPT", ""), "")
    if not os.environ.get("AUTODIANN_UI_URL"):
        print("autodiann-ui askpass: not started by autodiann-ui", file=sys.stderr)
        return 1
    try:
        pid = _call("POST", "/api/askpass", {"text": text, "kind": kind})["id"]
        while True:
            r = _call("GET", f"/api/askpass/{pid}")
            if r["state"] == "answered":
                sys.stdout.write(r["answer"] + "\n")
                sys.stdout.flush()
                return 0
            if r["state"] != "pending":
                return 1
    except (OSError, ValueError, KeyError) as e:
        print(f"autodiann-ui askpass: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
