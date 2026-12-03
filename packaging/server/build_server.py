#!/usr/bin/env python3
"""Build the autodiann server bundle: dist/autodiann-server-<version>.tar.gz.

The bundle holds everything the cluster needs, installed by its install.sh:

    autodiann-server-<version>/
        install.sh  manifest.json
        autodiann/      the pipeline scripts (this repository, without ui/)
        proteomeio/     proteomeio at packaging/PROTEOMEIO_REF (a branch, normally
                        main: each build takes its current commit and records it)
        envs/           omics.yml, alphaviz.yml (+ *.conda-lock.yml if present)
        bin/micromamba  only with --micromamba

Files are taken from the working trees (tracked files only), so a local build
includes uncommitted edits; the manifest records each commit and whether the
tree was dirty.

    python3 packaging/server/build_server.py [--proteomeio PATH] [--into DIR]
"""

import argparse
import hashlib
import io
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PACKAGING = HERE.parent
REPO = PACKAGING.parent
PROTEOMEIO_URL = "https://github.com/DeMarcoLab/proteomeio.git"
ENVS = ("omics", "alphaviz")


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout


def tracked(repo, exclude=()):
    """Tracked files of a checkout that exist in its working tree."""
    out = []
    for rel in git(repo, "ls-files", "-z").split("\0"):
        if rel and not rel.startswith(tuple(exclude)) and (repo / rel).is_file():
            out.append(rel)
    return sorted(out)


def describe(repo):
    return {"commit": git(repo, "rev-parse", "HEAD").strip(),
            "dirty": bool(git(repo, "status", "--porcelain", "--untracked-files=no").strip())}


def proteomeio_checkout(path, ref, tmp):
    """A proteomeio checkout: path if given (its working tree as is), else a
    clone of PROTEOMEIO_URL at ref."""
    if path:
        p = Path(path).expanduser().resolve()
        if not (p / "process.py").is_file():
            sys.exit(f"{p} is not a proteomeio checkout (no process.py)")
        return p
    d = Path(tmp) / "proteomeio"
    # A branch or tag: just its tip. A commit SHA can't be cloned by name, so
    # fall back to a full clone and check it out.
    r = subprocess.run(["git", "clone", "--quiet", "--depth", "1", "--branch", ref,
                        PROTEOMEIO_URL, str(d)], capture_output=True, text=True)
    if r.returncode != 0:
        shutil.rmtree(d, ignore_errors=True)
        subprocess.run(["git", "clone", "--quiet", PROTEOMEIO_URL, str(d)], check=True)
        subprocess.run(["git", "checkout", "--quiet", ref], cwd=d, check=True)
    return d


def add_file(tar, src, arcname, mode=None):
    info = tar.gettarinfo(str(src), arcname)
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    if mode is not None:
        info.mode = mode
    with open(src, "rb") as f:
        tar.addfile(info, f)


def add_bytes(tar, data, arcname, mode=0o644):
    info = tarfile.TarInfo(arcname)
    info.size = len(data)
    info.mode = mode
    info.mtime = int(time.time())
    tar.addfile(info, io.BytesIO(data))


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def build(out_dir, proteomeio=None, micromamba=None, version=None):
    version = version or (PACKAGING / "VERSION").read_text().strip()
    ref = (PACKAGING / "PROTEOMEIO_REF").read_text().strip()
    top = f"autodiann-server-{version}"
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / f"{top}.tar.gz"

    with tempfile.TemporaryDirectory() as tmp:
        pio = proteomeio_checkout(proteomeio, ref, tmp)
        env_files = []
        for name in ENVS:
            for f in (f"{name}.yml", f"{name}.conda-lock.yml"):
                if (HERE / "envs" / f).is_file():
                    env_files.append(f)
        manifest = {
            "name": "autodiann-server",
            "version": version,
            "built_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "autodiann": describe(REPO),
            # The exact commit bundled; ref is what PROTEOMEIO_REF asked for
            # (None with --proteomeio: that working tree as is).
            "proteomeio": dict(describe(pio), ref=None if proteomeio else ref),
            "envs": {n: sha256(HERE / "envs" / (f"{n}.conda-lock.yml"
                                                 if (HERE / "envs" / f"{n}.conda-lock.yml").is_file()
                                                 else f"{n}.yml"))[:12] for n in ENVS},
        }
        part = dest.with_name(dest.name + ".part")
        with tarfile.open(part, "w:gz", format=tarfile.PAX_FORMAT) as tar:
            add_file(tar, HERE / "install.sh", f"{top}/install.sh", 0o755)
            add_bytes(tar, (json.dumps(manifest, indent=2) + "\n").encode(),
                      f"{top}/manifest.json")
            for rel in tracked(REPO, exclude=("ui/", "packaging/", ".github/")):
                mode = 0o755 if rel.endswith(".sh") else 0o644
                add_file(tar, REPO / rel, f"{top}/autodiann/{rel}", mode)
            for rel in tracked(pio):
                add_file(tar, pio / rel, f"{top}/proteomeio/{rel}", 0o644)
            for f in env_files:
                add_file(tar, HERE / "envs" / f, f"{top}/envs/{f}", 0o644)
            if micromamba:
                add_file(tar, Path(micromamba), f"{top}/bin/micromamba", 0o755)
        part.replace(dest)
    (out_dir / f"{dest.name}.sha256").write_text(f"{sha256(dest)}  {dest.name}\n")
    return dest, manifest


def main(argv=None):
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--out", default=str(REPO / "dist"), help="output folder (default dist/)")
    ap.add_argument("--proteomeio", help="proteomeio checkout to bundle (default: clone at "
                    "PROTEOMEIO_REF; a sibling ../proteomeio is NOT used implicitly)")
    ap.add_argument("--micromamba", help="micromamba binary (linux-64) to bundle; by default "
                    "install.sh downloads it on the cluster")
    ap.add_argument("--version", help="override packaging/VERSION")
    ap.add_argument("--into", help="also copy the bundle into this folder, replacing any "
                    "other bundle there (e.g. ui/autodiann_ui/server_bundle)")
    args = ap.parse_args(argv)
    dest, manifest = build(args.out, args.proteomeio, args.micromamba, args.version)
    print(f"{dest}  ({dest.stat().st_size / 1e6:.1f} MB)")
    for k in ("autodiann", "proteomeio"):
        m = manifest[k]
        at = f"{m['ref']} @ " if m.get("ref") else ""
        print(f"  {k}: {at}{m['commit'][:10]}{' (dirty)' if m['dirty'] else ''}")
    if args.into:
        into = Path(args.into)
        into.mkdir(parents=True, exist_ok=True)
        for old in into.glob("autodiann-server-*.tar.gz"):
            old.unlink()
        shutil.copy2(dest, into / dest.name)
        print(f"  copied to {into / dest.name}")


if __name__ == "__main__":
    main()
