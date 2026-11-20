"""Window focus around an interactive SSH login.

A password / MFA prompt appears in the terminal running autodiann-ui, which
is usually behind the browser. These helpers bring that terminal forward
when a prompt starts and return to the browser once the login succeeds.
Activation is macOS-only; elsewhere the terminal bell is all we can do.
"""

import os
import subprocess
import sys
import threading
import time
import webbrowser
from typing import Optional


def _run(cmd):
    try:
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, timeout=3)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def frontmost_app():
    """Bundle id of the frontmost macOS app ('' if unknown)."""
    if sys.platform != "darwin":
        return ""
    return _run(["osascript", "-e", "id of application (path to frontmost application as text)"])


def activate(bundle_id):
    if sys.platform == "darwin" and bundle_id:
        _run(["open", "-b", bundle_id])
        return True
    return False


def focus_terminal():
    """Bring the terminal running autodiann-ui to the front (macOS sets
    __CFBundleIdentifier for processes started from an app), and ring the
    bell for terminals that flag it."""
    print("\a", end="", file=sys.stderr, flush=True)
    activate(os.environ.get("__CFBundleIdentifier", ""))


def wait_login(conn, timeout: "Optional[float]" = 900.0):
    """Wait while an interactive login is in progress (timeout None: as
    long as it takes); the final status."""
    end = None if timeout is None else time.monotonic() + timeout
    status = conn.status()
    while status == "connecting" and (end is None or time.monotonic() < end):
        time.sleep(0.5)
        status = conn.status()
    return status


def prompt_then_return(conn, url):
    """For a login started from the browser: show the terminal prompt, and
    when it succeeds go back to the browser (the app that was in front, or
    the UI's URL when that is unknown)."""
    browser = frontmost_app()
    focus_terminal()

    def back():
        if wait_login(conn) != "connected":
            return
        if not activate(browser) and url:
            webbrowser.open(url)

    threading.Thread(target=back, daemon=True).start()
