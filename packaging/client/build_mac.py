#!/usr/bin/env python3
"""Build Autodiann.app and dist/Autodiann-<version>-macos-<arch>.dmg.

    python3 packaging/client/build_mac.py [--arch arm64|x86_64]
        [--server-bundle TARBALL] [--proteomeio PATH] [--python-tarball PATH]

The app holds its own Python (python-build-standalone), the autodiann_ui
package and the server bundle. Opening it starts autodiann-ui in the
background (--gui: login prompts in the page) and opens the browser; opening
it again while it runs just brings the page back.

Signing: set MAC_SIGN_ID (a "Developer ID Application: …" identity) to sign,
and also MAC_NOTARY_PROFILE (a notarytool keychain profile) to notarize.
Unsigned, users allow it once in System Settings > Privacy & Security > Open
Anyway; updates installed from Settings > Updates (autodiann_ui.macupdate)
are not quarantined and need no approval.
"""

import argparse
import os
import platform
import plistlib
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

BUNDLE_ID = "org.demarcolab.autodiann"
TRIPLES = {"arm64": "aarch64-apple-darwin", "x86_64": "x86_64-apple-darwin"}

# The app's executable: start autodiann-ui detached and return at once, so
# LaunchServices sees the app finish and a second click launches this again
# (which then just reopens the page of the running instance).
#
# Opened straight from the disk image, it first offers to move itself to
# Applications (autodiann_ui.macmove); exit 10 there means the moved copy
# has been opened and the image will be ejected, so this one stops.
LAUNCHER = """#!/bin/sh
APP="$(cd "$(dirname "$0")/.." && pwd)"
PY="$APP/Resources/python/bin/python3"
export PYTHONPATH="$APP/Resources/app" PYTHONDONTWRITEBYTECODE=1
LOG="$HOME/Library/Application Support/autodiann-ui"
mkdir -p "$LOG"
"$PY" -m autodiann_ui.macmove "$(dirname "$APP")" >>"$LOG/launcher.log" 2>&1 </dev/null
[ $? -eq 10 ] && exit 0
cd /
nohup "$PY" -m autodiann_ui --gui "$@" >>"$LOG/launcher.log" 2>&1 </dev/null &
exit 0
"""


# -- the disk image window --------------------------------------------------------
# Opened, the image shows the app and an Applications link side by side over
# a background with an arrow and a caption. The layout is set by asking
# Finder to arrange the mounted (read-write) image, which saves it in the
# image's .DS_Store; then the image is compressed. Where Finder cannot be
# scripted (no GUI session, automation not allowed) the image is plain.

WIN_W, WIN_H, ICON = 640, 400, 128
APP_POS, APPS_POS = (170, 185), (470, 185)  # icon centres, from the top left

BACKGROUND_JS = """ObjC.import('AppKit');
function run(argv) {
    const out = argv[0], scale = Number(argv[1]), W = %(w)d, H = %(h)d;
    const rep = $.NSBitmapImageRep.alloc.initWithBitmapDataPlanesPixelsWidePixelsHighBitsPerSampleSamplesPerPixelHasAlphaIsPlanarColorSpaceNameBytesPerRowBitsPerPixel(
        null, W * scale, H * scale, 8, 4, true, false, $.NSDeviceRGBColorSpace, 0, 0);
    rep.setSize($.NSMakeSize(W, H));
    $.NSGraphicsContext.saveGraphicsState;
    $.NSGraphicsContext.setCurrentContext($.NSGraphicsContext.graphicsContextWithBitmapImageRep(rep));
    const grad = $.NSGradient.alloc.initWithStartingColorEndingColor(
        $.NSColor.colorWithSRGBRedGreenBlueAlpha(0.98, 0.98, 0.99, 1),
        $.NSColor.colorWithSRGBRedGreenBlueAlpha(0.91, 0.93, 0.96, 1));
    grad.drawInRectAngle($.NSMakeRect(0, 0, W, H), 270);
    // The arrow, from the app to Applications at icon height (AppKit's y is
    // from the bottom).
    const y = H - %(y)d, x0 = %(x0)d, x1 = %(x1)d;
    $.NSColor.colorWithSRGBRedGreenBlueAlpha(0.18, 0.44, 0.87, 1).set;
    const shaft = $.NSBezierPath.bezierPath;
    shaft.setLineWidth(7); shaft.setLineCapStyle($.NSLineCapStyleRound);
    shaft.moveToPoint($.NSMakePoint(x0, y)); shaft.lineToPoint($.NSMakePoint(x1 - 18, y));
    shaft.stroke;
    const head = $.NSBezierPath.bezierPath;
    head.moveToPoint($.NSMakePoint(x1, y)); head.lineToPoint($.NSMakePoint(x1 - 26, y + 17));
    head.lineToPoint($.NSMakePoint(x1 - 26, y - 17)); head.closePath; head.fill;
    function text(s, size, weight, ty, alpha) {
        const attrs = $.NSDictionary.dictionaryWithObjectsForKeys(
            $([$.NSFont.systemFontOfSizeWeight(size, weight),
               $.NSColor.colorWithSRGBRedGreenBlueAlpha(0.15, 0.17, 0.22, alpha)]),
            $([$.NSFontAttributeName, $.NSForegroundColorAttributeName]));
        const str = $(s), sz = str.sizeWithAttributes(attrs);
        str.drawAtPointWithAttributes($.NSMakePoint((W - sz.width) / 2, H - ty), attrs);
    }
    text('Drag Autodiann to Applications to install', 17, 0.3, %(t1)d, 0.9);
    text('Then eject this disk image and open Autodiann from Applications.', 12, 0, %(t2)d, 0.6);
    $.NSGraphicsContext.restoreGraphicsState;
    rep.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $()).writeToFileAtomically(out, true);
}""" % {"w": WIN_W, "h": WIN_H, "y": APP_POS[1], "x0": APP_POS[0] + ICON // 2 + 22,
        "x1": APPS_POS[0] - ICON // 2 - 22, "t1": 318, "t2": 344}

FINDER_JS = """on run argv
    set volName to item 1 of argv
    tell application "Finder"
        tell disk volName
            open
            set current view of container window to icon view
            set toolbar visible of container window to false
            set statusbar visible of container window to false
            set the bounds of container window to {160, 120, %(r)d, %(b)d}
            set opts to the icon view options of container window
            set arrangement of opts to not arranged
            set icon size of opts to %(icon)d
            set text size of opts to 13
            set background picture of opts to file ".background:background.tiff"
            set position of item "Autodiann.app" of container window to {%(ax)d, %(ay)d}
            set position of item "Applications" of container window to {%(px)d, %(py)d}
            update without registering applications
            delay 1
            close
            open
            delay 1
            close
        end tell
    end tell
end run""" % {"r": 160 + WIN_W, "b": 120 + WIN_H, "icon": ICON, "ax": APP_POS[0],
              "ay": APP_POS[1], "px": APPS_POS[0], "py": APPS_POS[1]}


def background(dest):
    """dest/background.tiff: the window background at 1x and 2x."""
    pngs = []
    for scale in (1, 2):
        png = dest / f"background{'@2x' if scale == 2 else ''}.png"
        subprocess.run(["osascript", "-l", "JavaScript", "-e", BACKGROUND_JS, str(png),
                        str(scale)], check=True, capture_output=True, timeout=60)
        pngs.append(str(png))
    tiff = dest / "background.tiff"
    subprocess.run(["tiffutil", "-cathidpicheck", *pngs, "-out", str(tiff)], check=True,
                   capture_output=True)
    for p in pngs:
        Path(p).unlink()
    return tiff


def hdiutil(*args, tries=8):
    """hdiutil, retried: right after a detach the image can still be held
    ("Resource temporarily unavailable" / "Resource busy"), often on CI, where
    XProtect scans new images. Waits up to about 2 minutes in all."""
    for i in range(tries):
        r = subprocess.run(["hdiutil", *args], stdout=subprocess.DEVNULL)
        if r.returncode == 0:
            return
        if i + 1 < tries:
            wait = min(5 * (i + 1), 20)
            print(f"hdiutil {args[0]} failed; retrying in {wait} s")
            time.sleep(wait)
    raise subprocess.CalledProcessError(r.returncode, ["hdiutil", *args])


def attached_devices(image):
    """The /dev/disk devices that image is attached as (none once detached)."""
    r = subprocess.run(["hdiutil", "info", "-plist"], capture_output=True)
    if r.returncode != 0:
        return []
    image = os.path.realpath(image)
    devs = []
    for img in plistlib.loads(r.stdout).get("images", []):
        if os.path.realpath(img.get("image-path", "")) == image:
            devs += [e["dev-entry"] for e in img.get("system-entities", [])
                     if "dev-entry" in e]
    return devs


def detach(image, mount):
    """Detach image (mounted at mount), forcing it if need be, and wait until
    hdiutil no longer lists it as attached."""
    for i in range(10):
        if subprocess.run(["hdiutil", "detach", str(mount), "-quiet"]).returncode == 0:
            break
        time.sleep(1)
    for i in range(10):
        devs = attached_devices(image)
        if not devs:
            return
        # The whole disk (shortest name, e.g. /dev/disk4, not /dev/disk4s1).
        subprocess.run(["hdiutil", "detach", min(devs, key=len), "-force", "-quiet"])
        time.sleep(2)
    print(f"warning: {image} still looks attached")


def make_dmg(stage, dmg, volname, style=True):
    """Compress stage into dmg; with style, lay out its window first."""
    if not style:
        hdiutil("create", "-volname", volname, "-srcfolder", str(stage), "-ov",
                "-format", "UDZO", str(dmg))
        return False
    mount = Path("/Volumes") / volname
    if mount.exists():
        sys.exit(f"{mount} is already mounted; eject it and build again")
    bgdir = stage / ".background"
    bgdir.mkdir()
    try:
        background(bgdir)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"warning: could not draw the disk image background ({e}); plain image")
        shutil.rmtree(bgdir)
        return make_dmg(stage, dmg, volname, style=False)
    shutil.copy2(common.icons() / "autodiann.icns", stage / ".VolumeIcon.icns")
    rw = dmg.with_name(dmg.stem + "-rw.dmg")
    rw.unlink(missing_ok=True)
    subprocess.run(["hdiutil", "create", "-volname", volname, "-srcfolder", str(stage),
                    "-fs", "HFS+", "-format", "UDRW", "-ov", str(rw)], check=True,
                   stdout=subprocess.DEVNULL)
    subprocess.run(["hdiutil", "attach", str(rw), "-readwrite", "-noverify", "-noautoopen"],
                   check=True, stdout=subprocess.DEVNULL)
    styled = False
    try:
        # The volume's custom-icon flag (kHasCustomIcon in its Finder info).
        subprocess.run(["xattr", "-wx", "com.apple.FinderInfo",
                        "0000000000000000040000000000000000000000000000000000000000000000",
                        str(mount)], capture_output=True)
        r = subprocess.run(["osascript", "-e", FINDER_JS, volname], capture_output=True,
                           text=True, timeout=120)
        styled = r.returncode == 0 and (mount / ".DS_Store").is_file()
        if not styled:
            print("warning: Finder could not lay out the disk image window "
                  f"({(r.stderr or 'no .DS_Store written').strip()}); the image works but "
                  "is unstyled. Allow your terminal to control Finder (System Settings > "
                  "Privacy & Security > Automation) and build again.")
        subprocess.run(["chmod", "-Rf", "go-w", str(mount)], capture_output=True)
        subprocess.run(["sync"])
    except subprocess.TimeoutExpired:
        print("warning: Finder did not answer; the disk image is unstyled")
    finally:
        detach(rw, mount)
    dmg.unlink(missing_ok=True)
    try:
        hdiutil("convert", str(rw), "-format", "UDZO", "-imagekey", "zlib-level=9",
                "-ov", "-o", str(dmg))
    except subprocess.CalledProcessError:
        # The styled image stays busy: a working, unstyled image beats no
        # release (the window layout is cosmetic).
        print("warning: could not compress the styled disk image; building a plain one")
        rw.unlink(missing_ok=True)
        dmg.unlink(missing_ok=True)
        shutil.rmtree(bgdir, ignore_errors=True)
        (stage / ".VolumeIcon.icns").unlink(missing_ok=True)
        return make_dmg(stage, dmg, volname, style=False)
    rw.unlink()
    return styled


def build(arch, bundle, python_tarball=None, out=None, style=True):
    ver = common.version()
    out = Path(out or common.REPO / "dist")
    work = common.REPO / "build" / f"macos-{arch}"
    # Assembled under a plain name and renamed to .app last (some sandboxes
    # refuse writes inside an existing .app).
    app = work / "Autodiann.bundle"
    shutil.rmtree(work, ignore_errors=True)
    res = app / "Contents" / "Resources"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    res.mkdir(parents=True)

    common.extract_python(common.python_standalone(TRIPLES[arch], python_tarball),
                          res / "python")
    common.stage_app(res / "app", bundle)
    shutil.copy2(common.icons() / "autodiann.icns", res / "autodiann.icns")
    exe = app / "Contents" / "MacOS" / "autodiann"
    exe.write_text(LAUNCHER)
    exe.chmod(0o755)
    with open(app / "Contents" / "Info.plist", "wb") as f:
        plistlib.dump({
            "CFBundleName": "Autodiann",
            "CFBundleDisplayName": "Autodiann",
            "CFBundleIdentifier": BUNDLE_ID,
            "CFBundleVersion": ver,
            "CFBundleShortVersionString": ver,
            "CFBundleExecutable": "autodiann",
            "CFBundleIconFile": "autodiann.icns",
            "CFBundlePackageType": "APPL",
            "LSMinimumSystemVersion": "11.0",
            # No Dock icon: the UI lives in the browser; quit it from the page.
            "LSUIElement": True,
            "NSHumanReadableCopyright": "DeMarco Lab",
        }, f)

    app = app.rename(work / "Autodiann.app")
    sign_id = os.environ.get("MAC_SIGN_ID")
    if sign_id:
        subprocess.run(["codesign", "--force", "--deep", "--options", "runtime",
                        "--timestamp", "--sign", sign_id, str(app)], check=True)

    # The disk image: the app and a link to /Applications to drag it onto.
    stage = work / "dmg"
    stage.mkdir()
    shutil.move(str(app), stage / app.name)
    (stage / "Applications").symlink_to("/Applications")
    out.mkdir(parents=True, exist_ok=True)
    dmg = out / f"Autodiann-{ver}-macos-{arch}.dmg"
    dmg.unlink(missing_ok=True)
    make_dmg(stage, dmg, f"Autodiann {ver}", style)
    if sign_id:
        subprocess.run(["codesign", "--force", "--timestamp", "--sign", sign_id, str(dmg)],
                       check=True)
        profile = os.environ.get("MAC_NOTARY_PROFILE")
        if profile:
            subprocess.run(["xcrun", "notarytool", "submit", str(dmg), "--keychain-profile",
                            profile, "--wait"], check=True)
            subprocess.run(["xcrun", "stapler", "staple", str(dmg)], check=True)
    common.sha256_file(dmg)
    return dmg, stage / app.name


def main(argv=None):
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--arch", choices=sorted(TRIPLES),
                    default="arm64" if platform.machine() == "arm64" else "x86_64")
    ap.add_argument("--server-bundle", help="server tarball to ship (default: build it)")
    ap.add_argument("--proteomeio", help="proteomeio checkout for the server bundle")
    ap.add_argument("--python-tarball", help="python-build-standalone install_only tarball")
    ap.add_argument("--out", help="output folder (default dist/)")
    ap.add_argument("--plain-dmg", action="store_true",
                    help="skip laying out the disk image window (needs Finder)")
    args = ap.parse_args(argv)
    if sys.platform != "darwin":
        sys.exit("build_mac.py needs macOS (hdiutil)")
    bundle = common.server_bundle(args.server_bundle, args.proteomeio)
    dmg, app = build(args.arch, bundle, args.python_tarball, args.out,
                     not args.plain_dmg)
    print(f"{dmg}  ({dmg.stat().st_size / 1e6:.0f} MB)\n  app: {app}")


if __name__ == "__main__":
    main()
