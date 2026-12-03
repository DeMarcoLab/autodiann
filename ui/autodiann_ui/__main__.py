"""autodiann-ui: start the local server and open the UI in a browser."""

import argparse
import json
import os
import shutil
import sys
import threading
import webbrowser
from urllib.request import Request, urlopen

from . import __version__, askpass, focus
from .server import App, make_server
from .store import Store

LOG_MAX = 5 << 20


def _gui_logging(path):
    """Without a terminal (started from the app icon, pythonw), output goes
    to a log file next to the settings."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file() and path.stat().st_size > LOG_MAX:
        path.replace(path.with_suffix(".log.1"))
    f = open(path, "a", buffering=1, encoding="utf-8", errors="replace")
    sys.stdout = sys.stderr = f


def _running_instance(path, token):
    """URL of an autodiann-ui already serving this settings file, or None."""
    try:
        info = json.loads(path.read_text())
        port = int(info["port"])
        req = Request(f"http://127.0.0.1:{port}/api/ping", headers={"X-Token": token})
        with urlopen(req, timeout=2) as r:
            if json.loads(r.read()).get("app") == "autodiann-ui":
                return f"http://127.0.0.1:{port}/#token={token}"
    except (OSError, ValueError, KeyError):
        pass
    return None


def _windows_console():
    """Windows with an OpenSSH too old for SSH_ASKPASS_REQUIRE: open a
    console window for ssh's password prompt (started without one)."""
    try:
        import ctypes
        if not ctypes.windll.kernel32.GetConsoleWindow():
            ctypes.windll.kernel32.AllocConsole()
    except (OSError, AttributeError):
        return False
    return True


def main(argv=None):
    ap = argparse.ArgumentParser(prog="autodiann-ui", description=__doc__)
    ap.add_argument("--port", type=int, default=8765,
                    help="local port (default 8765; another is picked if busy)")
    ap.add_argument("--no-browser", action="store_true",
                    help="print the URL instead of opening a browser")
    ap.add_argument("--gui", action="store_true",
                    help="started from the app icon: log in through the page, log to a file")
    ap.add_argument("--state", help="settings file (default: per-user config dir)")
    ap.add_argument("--version", action="version", version=__version__)
    args = ap.parse_args(argv)

    store = Store(args.state)
    instance = store.path.with_name("instance.json")
    if args.gui or sys.stdout is None:
        _gui_logging(store.path.with_name("autodiann-ui.log"))

    # Clicking the icon again just brings the open UI back.
    url = _running_instance(instance, store.data["token"])
    if url:
        print(f"autodiann-ui is already running: {url}")
        if not args.no_browser:
            webbrowser.open(url)
        return

    app = App(store)
    app.start_local_driver()
    server = make_server(app, args.port)
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/#token={store.data['token']}"
    askpass.configure(f"http://127.0.0.1:{port}", store.data["token"], gui=args.gui,
                      directory=store.path.parent)
    if args.gui and os.name == "nt" and not askpass.supported() and _windows_console():
        askpass.use_console()
    try:
        instance.write_text(json.dumps({"pid": os.getpid(), "port": port}))
    except OSError:
        pass

    print(f"autodiann-ui {__version__}")
    print(f"Open: {url}")
    if askpass.use_browser():
        print("SSH login prompts appear in the page. Quit from the page's menu.")
    else:
        print("Keep this terminal open; SSH login prompts appear here. Ctrl-C to quit.")
    if not shutil.which("ssh"):
        print("WARNING: the ssh command was not found. Install the OpenSSH client"
              + (" (Settings > System > Optional features > OpenSSH Client)."
                 if sys.platform == "win32" else "."), file=sys.stderr)
    sys.stdout.flush()

    stop = threading.Event()
    app.quit = stop.set
    if sys.platform != "win32":
        # For Settings > Updates: re-exec on the same port, without opening
        # another browser tab (the open page reloads itself).
        argv = [sys.executable, "-m", "autodiann_ui", "--port", str(port), "--no-browser"]
        if args.gui:
            argv.append("--gui")
        if args.state:
            argv += ["--state", args.state]
        app.restart_argv = argv
    if not args.no_browser:
        app.url = url  # reconnects from the browser return to it after a login
    # Serve while logging in, so a page left open from before keeps working.
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        if askpass.use_browser():
            # The login prompts are shown by the page: open it first.
            if not args.no_browser:
                webbrowser.open(url)
            if store.profile():
                threading.Thread(target=app.conn().connect, daemon=True).start()
        else:
            # Log in first: the browser opens only once a password / MFA
            # prompt here has been answered.
            if store.profile() and askpass.terminal_ok():
                conn = app.conn()
                if conn.connect() == "connecting":
                    focus.wait_login(conn, timeout=None)
                if conn.status() != "connected" and conn.message:
                    print(conn.message, file=sys.stderr)
            if not args.no_browser:
                webbrowser.open(url)
        while not stop.wait(1.0):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
        app.prompts.cancel_all()
        app.close()
        try:
            if json.loads(instance.read_text()).get("pid") == os.getpid():
                instance.unlink()
        except (OSError, ValueError):
            pass
        print("\nautodiann-ui stopped. Running jobs are not affected.")


if __name__ == "__main__":
    main()
