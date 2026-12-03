#!/usr/bin/env python3
"""Build dist/autodiann-<version>-linux-x86_64.tar.gz.

    python3 packaging/client/build_linux.py [--server-bundle TARBALL]
        [--proteomeio PATH] [--python-tarball PATH]

Users unpack it and run ./install.sh: it copies the app to
~/.local/share/autodiann, puts an `autodiann` command in ~/.local/bin and an
Autodiann entry (with icon) in the desktop's application menu.
"""

import argparse
import shutil
import sys
import tarfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

TRIPLE = "x86_64-unknown-linux-gnu"

LAUNCHER = """#!/bin/sh
# Start autodiann-ui with the bundled Python. From the menu entry: --gui.
HERE="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
export PYTHONPATH="$HERE/app" PYTHONDONTWRITEBYTECODE=1
exec "$HERE/python/bin/python3" -m autodiann_ui "$@"
"""

INSTALL = """#!/bin/sh
# Install Autodiann for this user (no root needed).
set -e
SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="${XDG_DATA_HOME:-$HOME/.local/share}/autodiann"
APPS="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
BIN="$HOME/.local/bin"
rm -rf "$DEST.new"
mkdir -p "$DEST.new" "$APPS" "$BIN"
cp -R "$SRC/python" "$SRC/app" "$SRC/autodiann" "$SRC/autodiann.png" "$SRC/uninstall.sh" "$DEST.new/"
rm -rf "$DEST" && mv "$DEST.new" "$DEST"
ln -sfn "$DEST/autodiann" "$BIN/autodiann"
cat > "$APPS/autodiann.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Autodiann
Comment=Run and monitor autodiann (DIA-NN) on your cluster
Exec="$DEST/autodiann" --gui
Icon=$DEST/autodiann.png
Terminal=false
Categories=Science;Education;
StartupNotify=false
EOF
chmod +x "$APPS/autodiann.desktop"
command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$APPS" >/dev/null 2>&1 || true
if [ -d "$HOME/Desktop" ] && [ "${1:-}" = "--desktop" ]; then
    cp "$APPS/autodiann.desktop" "$HOME/Desktop/" && chmod +x "$HOME/Desktop/autodiann.desktop"
fi
echo "Installed Autodiann in $DEST."
echo "Open it from your applications menu, or run: autodiann --gui"
case ":$PATH:" in *":$BIN:"*) ;; *) echo "(add $BIN to your PATH to use the autodiann command)" ;; esac
"""

UNINSTALL = """#!/bin/sh
# Remove Autodiann (settings in ~/.config/autodiann-ui are kept).
D="${XDG_DATA_HOME:-$HOME/.local/share}"
rm -rf "$D/autodiann" "$D/applications/autodiann.desktop" "$HOME/Desktop/autodiann.desktop"
[ -L "$HOME/.local/bin/autodiann" ] && rm -f "$HOME/.local/bin/autodiann"
echo "Autodiann removed."
"""


def build(bundle, python_tarball=None, out=None):
    ver = common.version()
    out = Path(out or common.REPO / "dist")
    name = f"autodiann-{ver}-linux-x86_64"
    work = common.REPO / "build" / "linux"
    shutil.rmtree(work, ignore_errors=True)
    stage = work / name
    stage.mkdir(parents=True)
    common.extract_python(common.python_standalone(TRIPLE, python_tarball), stage / "python")
    common.stage_app(stage / "app", bundle)
    shutil.copy2(common.icons() / "autodiann.png", stage / "autodiann.png")
    for fname, text in (("autodiann", LAUNCHER), ("install.sh", INSTALL),
                        ("uninstall.sh", UNINSTALL)):
        (stage / fname).write_text(text)
        (stage / fname).chmod(0o755)
    out.mkdir(parents=True, exist_ok=True)
    dest = out / f"{name}.tar.gz"
    with tarfile.open(dest, "w:gz") as t:
        t.add(stage, arcname=name)
    common.sha256_file(dest)
    return dest


def main(argv=None):
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--server-bundle", help="server tarball to ship (default: build it)")
    ap.add_argument("--proteomeio", help="proteomeio checkout for the server bundle")
    ap.add_argument("--python-tarball", help="python-build-standalone install_only tarball")
    ap.add_argument("--out", help="output folder (default dist/)")
    args = ap.parse_args(argv)
    bundle = common.server_bundle(args.server_bundle, args.proteomeio)
    dest = build(bundle, args.python_tarball, args.out)
    print(f"{dest}  ({dest.stat().st_size / 1e6:.0f} MB)")


if __name__ == "__main__":
    main()
