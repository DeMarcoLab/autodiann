"""autodiann-ui: start the local server and open the UI in a browser."""

import argparse
import shutil
import sys
import webbrowser

from . import __version__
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

    # Log in now, so a password / MFA prompt lands here before the browser opens.
    if store.profile() and sys.stdin.isatty():
        status = app.conn().connect()
        if status == "disconnected":
            print(app.conn().message, file=sys.stderr)

    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        app.close()
        print("\nautodiann-ui stopped. Running jobs are not affected.")


if __name__ == "__main__":
    main()
