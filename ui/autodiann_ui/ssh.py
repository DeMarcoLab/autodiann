"""SSH transport: the system ssh client over one shared ControlMaster connection.

Using the system client means the user's ~/.ssh/config (aliases, ProxyJump,
keys, agent) and any password / Duo prompt work as they do in a terminal.
The master connection is opened once: silently if key login works, otherwise
interactively in the terminal running autodiann-ui. Every remote command then
runs over it with BatchMode, so commands never prompt.

Remote scripts are sent on stdin to `bash -l -s`; the login shell only ever
parses that fixed command, never anything user-supplied.
"""

import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import askpass

BEGIN = b"__ADUI_BEGIN__\n"


class NotConnected(Exception):
    """No live SSH connection to the cluster."""


class RemoteError(Exception):
    """A remote command could not be run, or failed unexpectedly."""


class Connection:
    def __init__(self, target):
        self.target = target
        ssh_dir = Path.home() / ".ssh"
        ssh_dir.mkdir(mode=0o700, exist_ok=True)
        # %C is a hash of (local host, remote host, port, user): short enough
        # for the macOS socket path limit and unique per destination.
        self.control_path = str(ssh_dir / "autodiann-ui-%C")
        self.message = ""
        self.opened_master = False
        self.key_login = False  # key-based login worked: safe to auto-reconnect
        self._last_auto = 0.0
        self._login = None
        self._login_err = None
        self._lock = threading.Lock()
        self._sessions = threading.BoundedSemaphore(4)

    def _opts(self):
        return ["-o", f"ControlPath={self.control_path}",
                "-o", "ServerAliveInterval=15",
                "-o", "ServerAliveCountMax=3",
                "-o", "ConnectTimeout=20"]

    def master_alive(self):
        try:
            r = subprocess.run(["ssh", *self._opts(), "-O", "check", self.target],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=10)
        except subprocess.TimeoutExpired:
            return False
        return r.returncode == 0

    def manual_command(self):
        """Command a user can run themselves to open the master connection."""
        return (f"ssh -M -N -f -o ControlPath={self.control_path} "
                f"-o ControlPersist=yes {self.target}")

    def status(self):
        if self._login is not None and self._login.poll() is None:
            return "connecting"
        if self.master_alive():
            return "connected"
        # After a drop (laptop sleep, network change), reconnect silently if
        # keys worked before; password / MFA logins wait for the user.
        if self.key_login and time.monotonic() - self._last_auto > 30:
            self._last_auto = time.monotonic()
            return self.connect(interactive=False)
        return "disconnected"

    def connect(self, interactive=True):
        """Open the master connection; returns the resulting status()."""
        with self._lock:
            if self._login is not None and self._login.poll() is None:
                return "connecting"
            if self.master_alive():
                return "connected"

            base = ["ssh", *self._opts(), "-M", "-N", "-f",
                    "-o", "ControlMaster=yes", "-o", "ControlPersist=yes"]
            # stderr goes to a file, not a pipe: the backgrounded master keeps
            # it open, so reading a pipe to EOF would hang.
            with tempfile.TemporaryFile() as err:
                try:
                    r = subprocess.run([*base, "-o", "BatchMode=yes", self.target],
                                       stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=err,
                                       timeout=60)
                    err.seek(0)
                    detail = err.read().decode(errors="replace").strip()
                except subprocess.TimeoutExpired:
                    r, detail = None, "timed out"
            if r is not None and r.returncode == 0 and self.master_alive():
                self.opened_master = True
                self.key_login = True
                self.message = ""
                return "connected"

            browser = askpass.use_browser()
            if not interactive or not (browser or askpass.terminal_ok()):
                self.message = (f"Key-based login failed ({detail or 'no detail'}). "
                                f"Log in from a terminal with:  {self.manual_command()}")
                return "disconnected"

            if browser:
                # Password / MFA login in the page: ssh runs askpass.py for
                # each prompt (no controlling tty, so it cannot use one).
                self.message = "Log in using the prompt shown on this page."
                # stderr to a file: the backgrounded master keeps it open.
                self._login_err = tempfile.TemporaryFile()
                self._login = subprocess.Popen(
                    [*base, self.target], env=askpass.ssh_env(), stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=self._login_err, start_new_session=True)
            else:
                # The prompt appears in the terminal that started
                # autodiann-ui (ssh reads it from the controlling tty).
                print(f"\n=== autodiann-ui: log in to {self.target} below ===",
                      file=sys.stderr, flush=True)
                self.message = ("Complete the login in the terminal where "
                                "autodiann-ui is running.")
                self._login = subprocess.Popen([*base, self.target])
            threading.Thread(target=self._await_login, args=(self._login,),
                             daemon=True).start()
            return "connecting"

    def _await_login(self, proc):
        rc = proc.wait()
        detail = ""
        err, self._login_err = self._login_err, None
        if err is not None:
            err.seek(0)
            detail = err.read().decode(errors="replace").strip()[-300:]
            err.close()
        if rc == 0 and self.master_alive():
            self.opened_master = True
            self.message = ""
            print("=== autodiann-ui: connected ===", file=sys.stderr, flush=True)
        else:
            self.message = (f"Login to {self.target} failed (ssh exit status {rc})"
                            + (f": {detail}" if detail else "."))

    def close(self):
        if self.opened_master:
            subprocess.run(["ssh", *self._opts(), "-O", "exit", self.target],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=10)
            self.opened_master = False

    def run(self, script, timeout=60):
        """Run a bash script remotely; returns (exit status, stdout after
        BEGIN, stderr text)."""
        if not self.master_alive():
            raise NotConnected(self.message or f"Not connected to {self.target}")
        cmd = ["ssh", *self._opts(), "-o", "ControlMaster=no", "-o", "BatchMode=yes",
               "-T", self.target, "bash -l -s"]
        with self._sessions:
            try:
                r = subprocess.run(cmd, input=script.encode(), capture_output=True,
                                   timeout=timeout)
            except subprocess.TimeoutExpired:
                raise RemoteError(f"remote command timed out after {timeout}s")
        return check_output(r.returncode, r.stdout, r.stderr, self.master_alive)

    def download(self, remote_path, local_dir):
        """Start copying remote_path (file or directory) into local_dir."""
        if not self.master_alive():
            raise NotConnected(self.message or f"Not connected to {self.target}")
        return ProcessJob(subprocess.Popen(
            ["scp", "-r", "-p", *self._opts(), "-o", "ControlMaster=no",
             "-o", "BatchMode=yes", f"{self.target}:{remote_path}", str(local_dir)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE))


class ProcessJob:
    """A download running as a copy process; wait() -> (ok, error text)."""

    def __init__(self, proc):
        self.proc = proc

    def wait(self):
        _, err = self.proc.communicate()
        ok = self.proc.returncode == 0
        return ok, "" if ok else err.decode(errors="replace").strip()[-500:]


def check_output(rc, stdout, stderr, alive=lambda: True):
    """Strip login-shell noise before the BEGIN marker; map failures."""
    if rc == 255 and not alive():
        raise NotConnected("Connection to the cluster was lost.")
    i = stdout.find(BEGIN)
    if i < 0:
        detail = stderr.decode(errors="replace").strip()[-500:]
        raise RemoteError(f"remote shell failed to start (exit status {rc}): {detail}")
    return rc, stdout[i + len(BEGIN):], stderr.decode(errors="replace")


class LocalShell:
    """Stand-in for Connection that runs scripts with the local bash (tests)."""

    def __init__(self, target="localhost"):
        self.target = target
        self.message = ""

    def status(self):
        return "connected"

    def connect(self, interactive=True):
        return "connected"

    def close(self):
        pass

    def run(self, script, timeout=60):
        r = subprocess.run(["bash", "-s"], input=script.encode(), capture_output=True,
                           timeout=timeout)
        return check_output(r.returncode, r.stdout, r.stderr)

    def download(self, remote_path, local_dir):
        return ProcessJob(subprocess.Popen(["cp", "-Rp", remote_path, str(local_dir)],
                                           stdout=subprocess.DEVNULL,
                                           stderr=subprocess.PIPE))
