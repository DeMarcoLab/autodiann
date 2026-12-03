#!/usr/bin/env python3
"""Build dist/Autodiann-<version>-windows-x64-setup.exe.

    python packaging/client/build_windows.py [--server-bundle TARBALL]
        [--proteomeio PATH] [--stage-only]

Stages build/windows/app (the Windows embeddable Python, the autodiann_ui
package with the server bundle, the icon), then compiles
packaging/client/windows/autodiann.iss with Inno Setup (iscc, on Windows).
--stage-only stops before that, so the staging can be checked anywhere.

The installer is per-user (no admin rights): it installs into
%LOCALAPPDATA%\\Programs\\Autodiann and adds Start-menu (and optionally
desktop) shortcuts that run `pythonw -m autodiann_ui --gui`.
"""

import argparse
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

ISS = common.HERE / "windows" / "autodiann.iss"


def stage(bundle, out_dir):
    ver = common.version()
    work = common.REPO / "build" / "windows"
    shutil.rmtree(work, ignore_errors=True)
    app = work / "app"
    py = app / "python"
    py.mkdir(parents=True)
    embed = common.download(common.WIN_EMBED_URL.format(ver=common.PY_VERSION, arch="amd64"))
    with zipfile.ZipFile(embed) as z:
        z.extractall(py)
    # The embeddable Python ignores PYTHONPATH and reads its search path from
    # pythonXY._pth; add the app folder (relative to that file).
    pth = next(py.glob("python3*._pth"))
    lines = pth.read_text().splitlines()
    if "..\\app" not in lines:
        lines.insert(1, "..\\app")
    pth.write_text("\r\n".join(lines) + "\r\n")
    common.stage_app(app / "app", bundle)
    shutil.copy2(common.icons() / "autodiann.ico", app / "autodiann.ico")
    return ver, work


def compile_installer(ver, work, out_dir):
    iscc = shutil.which("iscc") or r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
    if not Path(iscc).is_file() and not shutil.which("iscc"):
        sys.exit("Inno Setup (iscc) not found: install it, or use --stage-only")
    out_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run([iscc, f"/DAppVersion={ver}", f"/DSourceDir={work / 'app'}",
                    f"/DOutputDir={out_dir}", str(ISS)], check=True)
    exe = out_dir / f"Autodiann-{ver}-windows-x64-setup.exe"
    common.sha256_file(exe)
    return exe


def main(argv=None):
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--server-bundle", help="server tarball to ship (default: build it)")
    ap.add_argument("--proteomeio", help="proteomeio checkout for the server bundle")
    ap.add_argument("--out", help="output folder (default dist/)")
    ap.add_argument("--stage-only", action="store_true", help="do not run Inno Setup")
    args = ap.parse_args(argv)
    out = Path(args.out or common.REPO / "dist")
    bundle = common.server_bundle(args.server_bundle, args.proteomeio)
    ver, work = stage(bundle, out)
    if args.stage_only:
        print(f"staged in {work / 'app'}")
        return
    exe = compile_installer(ver, work, out)
    print(f"{exe}  ({exe.stat().st_size / 1e6:.0f} MB)")


if __name__ == "__main__":
    main()
