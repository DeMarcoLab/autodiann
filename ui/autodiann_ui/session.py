"""SSH transport for Windows: one long-lived ssh session running a remote bash.

Windows' OpenSSH client has no ControlMaster, so the shared-connection
transport in ssh.py would need a fresh login (password / Duo) per command.
Instead this keeps a single `ssh <host> bash -l` running and sends each
script to it on stdin. The remote side runs the script with its output
captured, then replies with a length-prefixed frame:

    __ADUI_FRAME__ <exit status> <stdout bytes> <stderr bytes>\\n<stdout><stderr>

Framing by length keeps the channel binary-safe, so downloads travel over the
same session as chunked reads (resumable, and no second login). Requests are
serialised; a download yields between chunks so status polls keep flowing.

The same class runs anywhere (tests drive it with a local bash), and can be
chosen on macOS/Linux with AUTODIANN_UI_TRANSPORT=session.
"""

import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from shlex import quote

from . import askpass

from .remote import script
from .ssh import NotConnected, RemoteError, check_output

FRAME = b"__ADUI_FRAME__ "
READY = b"__ADUI_READY__"
CHUNK = 4 * 1024 * 1024

# Defined once in the remote shell. Each request arrives as a heredoc; the
# script runs in a child bash with stdin from /dev/null so it can never read
# the session's own input.
_INIT = r'''
__adui_run() {
    local s rc
    s=$(mktemp "${TMPDIR:-/tmp}/adui.XXXXXX") || { printf '\n__ADUI_FRAME__ 254 0 0\n'; return; }
    cat > "$s"
    bash "$s" </dev/null >"$s.o" 2>"$s.e"
    rc=$?
    printf '\n__ADUI_FRAME__ %d %d %d\n' "$rc" "$(( $(wc -c <"$s.o") ))" "$(( $(wc -c <"$s.e") ))"
    cat "$s.o" "$s.e"
    rm -f "$s" "$s.o" "$s.e"
}
echo __ADUI_READY__
'''

# Remote listing for a download: [[remote path, relative path, size, mtime]].
_LIST = r'''
python3 - {path} <<'PYEOF'
import json, os, sys
p = sys.argv[1].rstrip("/") or "/"
base = os.path.dirname(p)
out = []
if os.path.isfile(p):
    st = os.stat(p)
    out.append([p, os.path.basename(p), st.st_size, int(st.st_mtime)])
elif os.path.isdir(p):
    for root, dirs, files in os.walk(p):
        dirs.sort()
        for f in sorted(files):
            full = os.path.join(root, f)
            try:
                st = os.stat(full)
            except OSError:
                continue
            out.append([full, os.path.relpath(full, base), st.st_size, int(st.st_mtime)])
else:
    sys.exit("No such file or directory: " + p)
print(json.dumps(out))
PYEOF
'''

_READ = ("import sys; f = open(sys.argv[1], 'rb'); f.seek(int(sys.argv[2])); "
         "sys.stdout.buffer.write(f.read(int(sys.argv[3])))")


class ShellSession:
    def __init__(self, target, command=None):
        self.target = target
        # Tests pass a local command (e.g. ["bash"]) in place of ssh.
        self._command = command
        self.message = ""
        self.key_login = False  # key-based login worked: safe to auto-reconnect
        self._last_auto = 0.0
        self._proc = None
        self._connecting = None
        self._lock = threading.Lock()       # one request at a time
        self._conn_lock = threading.Lock()  # one connection attempt at a time

    # -- connection -------------------------------------------------------------

    def _ssh_command(self, batch):
        if self._command:
            return list(self._command)
        if not shutil.which("ssh"):
            raise NotConnected(
                "The ssh command was not found. On Windows, install the OpenSSH "
                "client (Settings > System > Optional features > OpenSSH Client).")
        cmd = ["ssh", "-T", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
               "-o", "ConnectTimeout=20"]
        if batch:
            cmd += ["-o", "BatchMode=yes"]
        return cmd + [self.target, "bash -l"]

    def _alive(self):
        return self._proc is not None and self._proc.poll() is None

    def status(self):
        if self._connecting is not None and self._connecting.is_alive():
            return "connecting"
        if self._alive():
            return "connected"
        if self.key_login and time.monotonic() - self._last_auto > 30:
            self._last_auto = time.monotonic()
            return self.connect(interactive=False)
        return "disconnected"

    def connect(self, interactive=True):
        with self._conn_lock:
            if self._connecting is not None and self._connecting.is_alive():
                return "connecting"
            if self._alive():
                return "connected"
            try:
                ok, detail = self._start(batch=True, wait=60)
            except NotConnected as e:
                self.message = str(e)
                return "disconnected"
            if ok:
                self.key_login = bool(not self._command)
                self.message = ""
                return "connected"
            browser = askpass.use_browser() and not self._command
            if not interactive or not (browser or askpass.terminal_ok()):
                self.message = (f"Key-based login failed ({detail or 'no detail'}). "
                                "Start autodiann-ui from a terminal to log in with a "
                                "password, or set up an SSH key.")
                return "disconnected"
            if browser:
                self.message = "Log in using the prompt shown on this page."
            else:
                print(f"\n=== autodiann-ui: log in to {self.target} below ===",
                      file=sys.stderr, flush=True)
                self.message = ("Complete the login in the terminal where autodiann-ui "
                                "is running.")
            self._connecting = threading.Thread(target=self._interactive, args=(browser,),
                                                daemon=True)
            self._connecting.start()
            return "connecting"

    def _interactive(self, browser=False):
        # ssh reads the password / MFA answer from the console, not stdin,
        # or (browser) from askpass.py, which asks the page.
        ok, detail = self._start(batch=False, wait=600, browser=browser)
        if ok:
            self.message = ""
            print("=== autodiann-ui: connected ===", file=sys.stderr, flush=True)
        else:
            self.message = f"Login to {self.target} failed{': ' + detail if detail else ''}."

    def _start(self, batch, wait, browser=False):
        """Start the session and wait for the remote shell; (ok, detail)."""
        self.close()
        err = tempfile.TemporaryFile() if batch or browser else None
        extra = {}
        if browser:
            # No console to prompt on: ssh asks through SSH_ASKPASS.
            extra["env"] = askpass.ssh_env()
            if os.name == "nt":
                extra["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            else:
                extra["start_new_session"] = True
        proc = subprocess.Popen(self._ssh_command(batch), stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=err, **extra)
        timer = threading.Timer(wait, proc.kill)
        timer.start()
        try:
            proc.stdin.write(_INIT.encode())
            proc.stdin.flush()
            # Skip whatever the login shell prints (motd, rc-file output).
            while True:
                line = proc.stdout.readline()
                if not line:
                    break
                if line.strip() == READY:
                    self._proc = proc
                    if err is not None:
                        err.close()  # ssh keeps its own handle
                    return True, ""
        except OSError:
            pass
        finally:
            timer.cancel()
        _stop(proc)
        detail = ""
        if err is not None:
            err.seek(0)
            detail = err.read().decode(errors="replace").strip()[-300:]
            err.close()
        return False, detail

    def close(self):
        proc, self._proc = self._proc, None
        if proc is not None:
            _stop(proc)

    # -- requests ---------------------------------------------------------------

    def _request(self, text, timeout):
        """Send one script; returns (exit status, stdout bytes, stderr bytes)."""
        with self._lock:
            proc = self._proc
            if proc is None or proc.poll() is not None:
                raise NotConnected(self.message or f"Not connected to {self.target}")
            eof = f"__ADUI_EOF_{secrets.token_hex(8)}__"
            timer = threading.Timer(timeout, proc.kill)
            timer.start()
            try:
                proc.stdin.write(f"__adui_run <<'{eof}'\n{text}\n{eof}\n".encode())
                proc.stdin.flush()
                while True:
                    line = proc.stdout.readline()
                    if not line:
                        raise EOFError
                    if line.startswith(FRAME):
                        rc, n_out, n_err = (int(x) for x in line[len(FRAME):].split())
                        break
                out = _read_exact(proc.stdout, n_out)
                err = _read_exact(proc.stdout, n_err)
            except (OSError, EOFError, ValueError):
                _stop(proc)
                if not timer.is_alive():
                    raise RemoteError(f"remote command timed out after {timeout}s")
                raise NotConnected("Connection to the cluster was lost.")
            finally:
                timer.cancel()
            return rc, out, err

    def run(self, text, timeout=60):
        rc, out, err = self._request(text, timeout)
        return check_output(rc, out, err)

    # -- downloads --------------------------------------------------------------

    def download(self, remote_path, local_dir):
        if not self._alive():
            raise NotConnected(self.message or f"Not connected to {self.target}")
        return _CallJob(lambda: self._fetch(remote_path, Path(local_dir)))

    def _fetch(self, remote_path, local_dir):
        rc, out, err = self.run(script(_LIST.format(path=quote(remote_path))))
        if rc != 0:
            raise RemoteError(err.strip() or f"cannot list {remote_path}")
        for remote, rel, size, mtime in json.loads(out):
            parts = [x for x in rel.split("/") if x]
            if not parts or ".." in parts:
                continue
            dest = local_dir.joinpath(*parts)
            self._fetch_file(remote, dest, size, mtime)

    def _fetch_file(self, remote, dest, size, mtime):
        # Like rsync's quick check: same size and mtime means already there.
        if dest.is_file() and dest.stat().st_size == size and int(dest.stat().st_mtime) == mtime:
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        offset = part.stat().st_size if part.is_file() else 0
        if offset > size:
            part.unlink()
            offset = 0
        with open(part, "ab") as f:
            while offset < size:
                n = min(CHUNK, size - offset)
                body = f"python3 -c {quote(_READ)} {quote(remote)} {offset} {n}"
                rc, data, err = self.run(script(body), timeout=300)
                if rc != 0 or not data:
                    raise RemoteError(f"reading {remote} failed: "
                                      f"{err.strip() or 'file changed while copying'}")
                f.write(data)
                offset += len(data)
        os.replace(part, dest)
        os.utime(dest, (mtime, mtime))


class _CallJob:
    """A download done by a function; wait() -> (ok, error text)."""

    def __init__(self, fn):
        self.fn = fn

    def wait(self):
        try:
            self.fn()
            return True, ""
        except (RemoteError, NotConnected, OSError, ValueError) as e:
            return False, str(e)


def _stop(proc):
    """End an ssh process (closing stdin lets it exit cleanly) and its pipes."""
    for stream in (proc.stdin, proc.stdout):
        try:
            stream.close()
        except OSError:
            pass
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def _read_exact(stream, n):
    chunks = []
    while n > 0:
        b = stream.read(n)
        if not b:
            raise EOFError
        chunks.append(b)
        n -= len(b)
    return b"".join(chunks)


def default_transport():
    """The connection class for this platform."""
    from .ssh import Connection
    if os.name == "nt" or os.environ.get("AUTODIANN_UI_TRANSPORT") == "session":
        return ShellSession
    return Connection
