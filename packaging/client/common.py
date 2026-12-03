"""Shared steps of the client builds: version, downloads, staging the app."""

import hashlib
import re
import shutil
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
PACKAGING = HERE.parent
REPO = PACKAGING.parent
UI = REPO / "ui" / "autodiann_ui"
CACHE = REPO / "build" / "cache"

# Relocatable CPython for macOS and Linux (python-build-standalone) and the
# Windows embeddable distribution. The app uses the standard library only.
PBS_TAG = "20241016"
PY_VERSION = "3.12.7"
PBS_URL = ("https://github.com/astral-sh/python-build-standalone/releases/download/"
           "{tag}/cpython-{ver}+{tag}-{triple}-install_only.tar.gz")
WIN_EMBED_URL = "https://www.python.org/ftp/python/{ver}/python-{ver}-embed-{arch}.zip"


def version():
    v = (PACKAGING / "VERSION").read_text().strip()
    sys.path.insert(0, str(UI.parent))
    try:
        from autodiann_ui import __version__
    finally:
        sys.path.pop(0)
    if __version__ != v:
        sys.exit(f"packaging/VERSION ({v}) and autodiann_ui.__version__ ({__version__}) differ")
    return v


def download(url, name=None):
    """url saved under build/cache (once)."""
    CACHE.mkdir(parents=True, exist_ok=True)
    dest = CACHE / (name or url.rsplit("/", 1)[-1].replace("%2B", "+"))
    if not dest.is_file():
        print(f"downloading {url}")
        part = dest.with_name(dest.name + ".part")
        with urllib.request.urlopen(url, timeout=120) as r, open(part, "wb") as f:
            shutil.copyfileobj(r, f)
        part.replace(dest)
    return dest


def python_standalone(triple, tarball=None):
    """Path of a python-build-standalone install_only tarball for triple."""
    if tarball:
        return Path(tarball)
    return download(PBS_URL.format(tag=PBS_TAG, ver=PY_VERSION, triple=triple))


def extract_python(tarball, dest):
    """Unpack an install_only tarball (top folder python/) as dest."""
    dest = Path(dest)
    tmp = dest.with_name(dest.name + ".unpack")
    shutil.rmtree(tmp, ignore_errors=True)
    # Leave out what the app never uses (tests, idle, tk, headers, terminfo:
    # whose case-only-different names also loop on macOS's file system).
    skip = re.compile(r"^python/(share|include)/|^python/lib/(tcl|tk|Tix|itcl|thread)[^/]*/"
                      r"|^python/lib/python3\.\d+/site-packages/pip|^python/lib/python3\.\d+/"
                      r"(test|idlelib|tkinter|turtledemo|ensurepip|lib2to3|config-[^/]*)/"
                      r"|\.a/$")  # static libraries
    with tarfile.open(tarball) as t:
        members = [m for m in t.getmembers() if not skip.match(m.name + "/")]
        if hasattr(tarfile, "data_filter"):
            t.extractall(tmp, members=members, filter="tar")
        else:
            t.extractall(tmp, members=members)
    shutil.rmtree(dest, ignore_errors=True)
    (tmp / "python").rename(dest)
    shutil.rmtree(tmp)
    # The Linux build ships an unstripped libpython (~200 MB of symbols).
    if sys.platform.startswith("linux") and shutil.which("strip"):
        for so in (dest / "lib").glob("libpython3*.so*"):
            if so.is_file() and not so.is_symlink():
                subprocess.run(["strip", "--strip-unneeded", str(so)], check=False)


def server_bundle(path=None, proteomeio=None):
    """The server bundle to ship: path if given, else built now."""
    if path:
        return Path(path)
    sys.path.insert(0, str(PACKAGING / "server"))
    try:
        import build_server
    finally:
        sys.path.pop(0)
    dest, _ = build_server.build(REPO / "dist", proteomeio)
    return dest


def stage_app(dest, bundle):
    """Copy the autodiann_ui package (with the server bundle) to
    dest/autodiann_ui."""
    pkg = Path(dest) / "autodiann_ui"
    shutil.rmtree(pkg, ignore_errors=True)
    shutil.copytree(UI, pkg, ignore=shutil.ignore_patterns(
        "__pycache__", "*.pyc", ".DS_Store", "server_bundle"))
    (pkg / "server_bundle").mkdir()
    shutil.copy2(bundle, pkg / "server_bundle" / Path(bundle).name)
    return pkg


def icons():
    d = HERE / "icons"
    if not (d / "autodiann.png").is_file() or (sys.platform == "darwin"
                                               and not (d / "autodiann.icns").is_file()):
        subprocess.run([sys.executable, str(HERE / "make_icons.py"), str(d)], check=True)
    return d


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    Path(f"{path}.sha256").write_text(f"{h.hexdigest()}  {Path(path).name}\n")
