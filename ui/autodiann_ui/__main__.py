"""autodiann-ui: start the local server and open the UI in a browser."""

import argparse
import shutil
import sys
import threading
import time
import webbrowser

from . import __version__, focus
from .server import App, make_server
from .store import Store


def main(argv=None):
    ap = argparse.ArgumentParser(prog="autodiann-ui", description=__doc__)
    ap.add_argument("--port", type=int, default=8765,
                    help="local port (default 8765; another is picked if busy)")
    ap.add_argument("--no-browser", action="store_true",
                    help="print the URL instead of opening a browser")
    ap.add_argument("--state", help="settings file (default: per-user config dir)")
    ap.add_argument("--version", action="version", version=__version__)
    args = ap.parse_args(argv)

    store = Store(args.state)
    app = App(store)
    app.start_local_driver()
    server = make_server(app, args.port)
    url = f"http://127.0.0.1:{server.server_address[1]}/#token={store.data['token']}"

    print(f"autodiann-ui {__version__}")
    print(f"Open: {url}")
    print("Keep this terminal open; SSH login prompts appear here. Ctrl-C to quit.")
    if not shutil.which("ssh"):
        print("WARNING: the ssh command was not found. Install the OpenSSH client"
              + (" (Settings > System > Optional features > OpenSSH Client)."
                 if sys.platform == "win32" else "."), file=sys.stderr)
    sys.stdout.flush()

    if sys.platform != "win32":
        # For Settings > Updates: re-exec on the same port, without opening
        # another browser tab (the open page reloads itself).
        app.restart_argv = [sys.executable, "-m", "autodiann_ui",
                            "--port", str(server.server_address[1]), "--no-browser"]
        if args.state:
            app.restart_argv += ["--state", args.state]
    if not args.no_browser:
        app.url = url  # reconnects from the browser return to it after a login
    # Serve while logging in, so a page left open from before keeps working.
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        # Log in first: the browser opens only once a password / MFA prompt
        # here has been answered.
        if store.profile() and sys.stdin.isatty():
            conn = app.conn()
            if conn.connect() == "connecting":
                focus.wait_login(conn, timeout=None)
            if conn.status() != "connected" and conn.message:
                print(conn.message, file=sys.stderr)
        if not args.no_browser:
            webbrowser.open(url)
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
        app.close()
        print("\nautodiann-ui stopped. Running jobs are not affected.")


if __name__ == "__main__":
    main()
