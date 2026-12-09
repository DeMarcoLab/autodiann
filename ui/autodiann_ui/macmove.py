"""macOS: when the app is opened straight from its disk image, offer to move
it to the Applications folder, then eject the image and reopen the moved app.

Run by the app's launcher before it starts autodiann-ui:

    python3 -m autodiann_ui.macmove /path/to/Autodiann.app

Exit status 0: carry on starting from where it is; 10: the app was moved and
reopened from Applications, so this copy should stop. Anything unexpected
lands on 0, so a failure here never stops the app from opening.

AUTODIANN_UI_MOVE=yes|no answers the question without a dialog (scripted
installs, tests).
"""

import ctypes
import ctypes.util
import json
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.request import Request, urlopen

MOVED = 10

ASK = """on run argv
    set {msg, iconPath} to argv
    try
        set r to display dialog msg with title "Autodiann" ¬
            buttons {"Not Now", "Move to Applications"} ¬
            default button "Move to Applications" cancel button "Not Now" ¬
            with icon (POSIX file iconPath as alias)
    on error number -128
        return "no"
    end try
    return "yes"
end run"""

TELL = """on run argv
    display dialog (item 1 of argv) with title "Autodiann" buttons {"OK"} ¬
        default button "OK" with icon caution
end run"""


def original_path(path):
    """Where a translocated app really is. Gatekeeper runs a quarantined app
    opened from a disk image (or Downloads) from a read-only random path
    (".../AppTranslocation/<uuid>/d/Autodiann.app"); ask Security.framework
    for the original, else look for it on the mounted volumes."""
    path = Path(path)
    if "/AppTranslocation/" not in str(path):
        return path
    try:
        cf = ctypes.CDLL(ctypes.util.find_library("CoreFoundation"))
        sec = ctypes.CDLL(ctypes.util.find_library("Security"))
        cf.CFURLCreateFromFileSystemRepresentation.restype = ctypes.c_void_p
        cf.CFURLCreateFromFileSystemRepresentation.argtypes = [
            ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_bool]
        cf.CFURLGetFileSystemRepresentation.restype = ctypes.c_bool
        cf.CFURLGetFileSystemRepresentation.argtypes = [
            ctypes.c_void_p, ctypes.c_bool, ctypes.c_char_p, ctypes.c_long]
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        sec.SecTranslocateCreateOriginalPathForURL.restype = ctypes.c_void_p
        sec.SecTranslocateCreateOriginalPathForURL.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        raw = os.fsencode(path)
        url = cf.CFURLCreateFromFileSystemRepresentation(None, raw, len(raw), True)
        orig = sec.SecTranslocateCreateOriginalPathForURL(url, None) if url else None
        if url:
            cf.CFRelease(url)
        if orig:
            buf = ctypes.create_string_buffer(4096)
            ok = cf.CFURLGetFileSystemRepresentation(orig, True, buf, len(buf))
            cf.CFRelease(orig)
            if ok:
                return Path(os.fsdecode(buf.value))
    except (OSError, AttributeError):
        pass
    for cand in Path("/Volumes").glob(f"*/{path.name}"):
        return cand
    return path


def image_mounts():
    """Mount points of the attached disk images."""
    try:
        out = subprocess.run(["hdiutil", "info", "-plist"], capture_output=True,
                             check=True, timeout=30).stdout
        info = plistlib.loads(out)
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
    return [e["mount-point"] for img in info.get("images", [])
            for e in img.get("system-entities", []) if e.get("mount-point")]


def disk_image_of(app):
    """The mount point of the disk image holding app, or None."""
    for mp in image_mounts():
        if Path(app) == Path(mp) or Path(mp) in Path(app).parents:
            return mp
    return None


def destination():
    """/Applications, or ~/Applications when that is not writable."""
    if os.access("/Applications", os.W_OK):
        return Path("/Applications")
    return Path.home() / "Applications"


def ask(dest_dir, icon):
    forced = os.environ.get("AUTODIANN_UI_MOVE", "").lower()
    if forced in ("yes", "no"):
        return forced == "yes"
    where = "Applications" if str(dest_dir) == "/Applications" else str(dest_dir)
    msg = (f"Autodiann is running from its disk image.\n\nMove it to {where}? "
           "The disk image is then ejected and Autodiann opens from there.")
    r = subprocess.run(["osascript", "-e", ASK, msg, str(icon)], capture_output=True, text=True)
    return r.stdout.strip() == "yes"


def tell(msg):
    if not os.environ.get("AUTODIANN_UI_MOVE"):
        subprocess.run(["osascript", "-e", TELL, msg], capture_output=True)


def quit_running():
    """Stop an autodiann-ui that is already running (perhaps from the copy
    about to be replaced), so the moved app starts fresh."""
    try:
        from .store import config_dir
        d = config_dir()
        info = json.loads((d / "instance.json").read_text())
        token = json.loads((d / "state.json").read_text())["token"]
        req = Request(f"http://127.0.0.1:{int(info['port'])}/api/quit", data=b"{}",
                      headers={"X-Token": token, "Content-Type": "application/json"})
        urlopen(req, timeout=3).close()
    except (OSError, ValueError, KeyError):
        pass


def install(src, dest_dir, name=None):
    """Copy the app bundle into dest_dir (as name, default its own),
    replacing an older copy; returns the new path."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = name or src.name
    dest = dest_dir / name
    tmp = dest_dir / f".{name}.new-{os.getpid()}"
    old = dest_dir / f".{name}.old-{os.getpid()}"
    shutil.rmtree(tmp, ignore_errors=True)
    subprocess.run(["ditto", str(src), str(tmp)], check=True, capture_output=True)
    # The user has just opened the app (Gatekeeper's check is done); without
    # this the copy would keep being translocated to a read-only path.
    subprocess.run(["xattr", "-dr", "com.apple.quarantine", str(tmp)], capture_output=True)
    if dest.exists() or dest.is_symlink():
        dest.rename(old)
    tmp.rename(dest)
    shutil.rmtree(old, ignore_errors=True)
    return dest


def eject_later(mount, pids):
    """Eject the disk image once these processes (the ones running from it)
    have exited. Runs from / so it does not keep the image busy itself."""
    waits = " ".join(str(p) for p in pids)
    script = (f'for p in {waits}; do while kill -0 $p 2>/dev/null; do sleep 0.2; done; done; '
              'for i in 1 2 3 4 5 6 7 8 9 10; do hdiutil detach -quiet "$1" && exit 0; '
              'sleep 1; done')
    subprocess.Popen(["/bin/sh", "-c", script, "eject", mount], cwd="/",
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def maybe_move(app, pids=()):
    """Offer the move when app is inside a disk image; True when it was moved
    and the moved copy opened."""
    app = Path(app)
    origin = original_path(app)
    mount = disk_image_of(origin)
    if not mount:
        return False
    dest_dir = destination()
    if not ask(dest_dir, app / "Contents" / "Resources" / "autodiann.icns"):
        return False
    try:
        quit_running()
        dest = install(origin, dest_dir)
    except (OSError, subprocess.CalledProcessError) as e:
        err = getattr(e, "stderr", b"") or b""
        tell(f"Could not move Autodiann to {dest_dir}:\n{e} {err.decode(errors='replace')}\n\n"
             "Drag it to Applications in the disk image window instead.")
        return False
    subprocess.run(["open", "-n", str(dest)], check=False)
    eject_later(mount, (os.getpid(), *pids))
    return True


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if sys.platform != "darwin" or not argv:
        return 0
    try:
        return MOVED if maybe_move(argv[0], [os.getppid()]) else 0
    except Exception as e:  # never stop the app from opening
        print(f"macmove: {e}", file=sys.stderr)
        return 0


if __name__ == "__main__":
    sys.exit(main())
