#!/bin/bash
# Install (or upgrade) the autodiann server bundle into PREFIX.
#
#   bash install.sh [--envs "omics alphaviz"] [--local] [PREFIX]
#
# --local: an install on a desktop (proteomeio for analyses run there):
# skips the checks for Slurm and DIA-NN.
#
# PREFIX defaults to the folder holding releases/ when this script is run
# from PREFIX/releases/<bundle>/, else ~/autodiann-server. Layout:
#
#   PREFIX/current -> releases/<bundle>       autodiann/, proteomeio/, manifest.json
#   PREFIX/envs/omics, PREFIX/envs/alphaviz   -> .<name>-<spec hash> (conda envs)
#   PREFIX/bin/micromamba                     used to build the envs
#   PREFIX/install_status.json, install.log   progress, read by autodiann-ui
#
# Safe to run again: an env is rebuilt only when its spec changed, and is
# built beside the old one and swapped in, so running jobs keep working.
# Needs bash, tar, curl or wget (for micromamba and packages) and internet
# access from this machine. Nothing here needs root.

set -u
umask 022

ENVS="omics alphaviz"
LOCAL=""
while [ $# -gt 0 ]; do
    case "$1" in
        --envs) ENVS=$2; shift 2 ;;
        --local) LOCAL=1; shift ;;
        -h|--help) sed -n '2,21p' "$0"; exit 0 ;;
        *) break ;;
    esac
done

REL=$(cd "$(dirname "$0")" && pwd -P)
if [ $# -ge 1 ]; then
    PREFIX=$1
elif [ "$(basename "$(dirname "$REL")")" = releases ]; then
    PREFIX=$(dirname "$(dirname "$REL")")
else
    PREFIX=$HOME/autodiann-server
fi
case "$PREFIX" in "~"*) PREFIX="$HOME${PREFIX#\~}" ;; esac
mkdir -p "$PREFIX" || { echo "ERROR: cannot create $PREFIX" >&2; exit 1; }
PREFIX=$(cd "$PREFIX" && pwd -P)  # physical: compared with pwd -P paths below

VERSION=$(sed -n 's/.*"version": *"\([^"]*\)".*/\1/p' "$REL/manifest.json" 2>/dev/null | head -n 1)
STATUS=$PREFIX/install_status.json
LOG=$PREFIX/install.log
LOCK=$PREFIX/.install.lock
WARN=""
STEP=""

status() {  # status <state> [step]
    STEP=${2:-$STEP}
    printf '{"state": "%s", "step": "%s", "version": "%s", "release": "%s", "envs": "%s", "warnings": [%s], "pid": %s, "updated_at": "%s"}\n' \
        "$1" "$STEP" "$VERSION" "$(basename "$REL")" "$ENVS" "$WARN" "$$" "$(date '+%Y-%m-%dT%H:%M:%S%z')" \
        > "$STATUS.tmp" && mv -f "$STATUS.tmp" "$STATUS"
}
warn() {
    echo "WARNING: $1"
    WARN="$WARN${WARN:+, }\"$(printf '%s' "$1" | sed 's/["\\]/\\&/g')\""
}
fail() {
    echo "ERROR: $1"
    status failed
    exit 1
}
step() {
    echo; echo "== $1 ($(date '+%H:%M:%S'))"
    status running "$1"
}
hashf() {
    if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -c1-12
    else shasum -a 256 "$1" | cut -c1-12; fi
}

# One install at a time.
if ! mkdir "$LOCK" 2>/dev/null; then
    other=$(cat "$LOCK/pid" 2>/dev/null)
    if [ -n "$other" ] && kill -0 "$other" 2>/dev/null; then
        echo "ERROR: another install (pid $other) is running in $PREFIX" >&2
        exit 3
    fi
    rm -rf "$LOCK"; mkdir "$LOCK" || exit 1
fi
echo $$ > "$LOCK/pid"
trap 'rm -rf "$LOCK"' EXIT

: > "$LOG"
exec > >(tee -a "$LOG") 2>&1
echo "autodiann server $VERSION -> $PREFIX on $(hostname) as ${USER:-$(whoami)}"
status running "starting"

# -- release files -----------------------------------------------------------
step "Installing files"
[ -f "$REL/autodiann/autodiann.sh" ] || fail "$REL is not an autodiann server bundle"
NAME=$(basename "$REL")
DEST=$PREFIX/releases/$NAME
mkdir -p "$PREFIX/releases"
if [ "$REL" != "$DEST" ]; then
    rm -rf "$DEST.tmp" && cp -R "$REL" "$DEST.tmp" || fail "copying to $DEST failed"
    rm -rf "$DEST" && mv "$DEST.tmp" "$DEST" || fail "moving to $DEST failed"
fi
OLD=$(cd "$PREFIX/current" 2>/dev/null && pwd -P)
# Site-local files that are not part of the bundle carry over.
if [ -n "$OLD" ] && [ "$OLD" != "$DEST" ]; then
    for f in autodiann/smtp_password; do
        [ -f "$OLD/$f" ] && [ ! -e "$DEST/$f" ] && cp -p "$OLD/$f" "$DEST/$f"
    done
fi
chmod +x "$DEST"/autodiann/*.sh 2>/dev/null

# -- cluster checks (warnings only) ------------------------------------------
if [ -z "$LOCAL" ]; then
step "Checking the cluster"
command -v python3 >/dev/null 2>&1 || warn "python3 is not on PATH; autodiann needs it on the login node"
command -v sbatch >/dev/null 2>&1 || warn "sbatch not found: is this a Slurm login node?"
command -v squeue >/dev/null 2>&1 || warn "squeue not found"
# module is a shell function set up by login shells, and this script runs
# detached; set it up the way the job scripts (process_run.sh) do.
if ! type module >/dev/null 2>&1; then
    for _mod_init in ${MODULESHOME:+"$MODULESHOME/init/bash"} \
                     /usr/share/lmod/lmod/init/bash \
                     /usr/local/lmod/lmod/init/bash \
                     /etc/profile.d/modules.sh; do
        [ -f "$_mod_init" ] && { . "$_mod_init" >/dev/null 2>&1; break; }
    done
fi
if ! command -v diann-linux >/dev/null 2>&1 && ! command -v diann >/dev/null 2>&1 \
   && ! { type module >/dev/null 2>&1 && module -t avail dia-nn 2>&1 | grep -qi 'dia-nn'; }; then
    warn "DIA-NN not found (no diann-linux on PATH, no dia-nn module); autodiann needs the dia-nn/2.2.0 module"
fi
fi

# -- micromamba ---------------------------------------------------------------
case "$(uname -s)-$(uname -m)" in
    Linux-x86_64) PLAT=linux-64 ;;
    Linux-aarch64) PLAT=linux-aarch64 ;;
    Linux-ppc64le) PLAT=linux-ppc64le ;;
    Darwin-arm64) PLAT=osx-arm64 ;;
    Darwin-x86_64) PLAT=osx-64 ;;
    *) PLAT= ;;
esac
MM=${AUTODIANN_MICROMAMBA:-}
if [ -n "$ENVS" ] && [ -z "$MM" ]; then
    step "Getting micromamba"
    MM=$PREFIX/bin/micromamba
    if [ -x "$REL/bin/micromamba" ] && [ ! -x "$MM" ]; then
        mkdir -p "$PREFIX/bin" && cp "$REL/bin/micromamba" "$MM"
    fi
    if [ ! -x "$MM" ]; then
        [ -n "$PLAT" ] || fail "no micromamba for $(uname -s) $(uname -m)"
        url=https://micro.mamba.pm/api/micromamba/$PLAT/latest
        mkdir -p "$PREFIX/bin"
        if command -v curl >/dev/null 2>&1; then
            curl -fsSL --retry 3 "$url" -o "$PREFIX/bin/micromamba.tar.bz2"
        else
            wget -q -O "$PREFIX/bin/micromamba.tar.bz2" "$url"
        fi || fail "downloading micromamba from $url failed (does this machine have internet access?)"
        tar -xjf "$PREFIX/bin/micromamba.tar.bz2" -C "$PREFIX" bin/micromamba \
            || fail "unpacking micromamba failed (is bzip2 installed?)"
        rm -f "$PREFIX/bin/micromamba.tar.bz2"
    fi
    "$MM" --version >/dev/null 2>&1 || fail "$MM does not run"
fi
export MAMBA_ROOT_PREFIX=$PREFIX/mamba
export CONDARC=$PREFIX/mamba/.condarc  # ignore the user's conda channels
# micromamba refuses a CONDARC that does not exist.
mkdir -p "$MAMBA_ROOT_PREFIX" && touch "$CONDARC" || fail "creating $CONDARC failed"

# -- conda envs ---------------------------------------------------------------
mkdir -p "$PREFIX/envs"
for name in $ENVS; do
    spec=$DEST/envs/$name.conda-lock.yml
    [ -f "$spec" ] || spec=$DEST/envs/$name.yml
    [ -f "$spec" ] || fail "no spec for env $name"
    # Lines marked "skip-on: <platform>" are packages the channels lack for
    # this platform; the R ones are installed with BiocManager below.
    if [ -n "$PLAT" ] && grep -q "skip-on:.*\b$PLAT\b" "$spec"; then
        grep -v "skip-on:.*\b$PLAT\b" "$spec" > "$PREFIX/envs/.$name.$PLAT.yml" \
            || fail "writing the $PLAT spec for $name failed"
        spec=$PREFIX/envs/.$name.$PLAT.yml
    fi
    h=$(hashf "$spec")
    real=$PREFIX/envs/.$name-$h
    link=$PREFIX/envs/$name
    if [ -x "$real/bin/python" ] && [ -f "$real/.adui_complete" ]; then
        echo "env $name is up to date ($h)"
    else
        step "Building the $name environment (this can take 10-30 minutes)"
        rm -rf "$real"
        "$MM" create -y -p "$real" -f "$spec" || fail "creating the $name env failed (see the log above)"
        if [ "$name" = omics ]; then
            # R packages the conda channels lack here (limpa: the Analysis
            # tab needs it; vsn: VSN normalisation only).
            for pkg in limpa vsn; do
                [ -d "$real/lib/R/library/$pkg" ] && continue
                echo "$pkg is not in the conda channels here; installing it with BiocManager"
                "$real/bin/Rscript" -e "BiocManager::install('$pkg', update = FALSE, ask = FALSE); \
                    if (!requireNamespace('$pkg', quietly = TRUE)) quit(status = 1)" \
                    || warn "installing $pkg with BiocManager failed; $( [ $pkg = limpa ] \
                        && echo 'the Analysis tab needs it' || echo 'VSN normalisation needs it')"
            done
        fi
        touch "$real/.adui_complete"
    fi
    # Point the link at the new env; a running job keeps the env it started with.
    prev=$(cd "$link" 2>/dev/null && pwd -P)
    [ -L "$link" ] || rm -rf "$link"
    ln -sfn ".$name-$h" "$link" || fail "linking $link failed"
    # Keep the env just replaced (jobs may still use it); remove older ones.
    for d in "$PREFIX/envs/.$name-"*; do
        [ -d "$d" ] || continue
        [ "$d" = "$real" ] && continue
        [ -n "$prev" ] && [ "$(cd "$d" && pwd -P)" = "$prev" ] && continue
        echo "removing old env $d"; rm -rf "$d"
    done
done
if [ -n "$ENVS" ] && [ -z "${AUTODIANN_MICROMAMBA:-}" ]; then
    "$MM" clean -a -y >/dev/null 2>&1 || true  # the package cache can be GBs
fi

# -- switch over -------------------------------------------------------------
step "Activating $NAME"
ln -sfn "releases/$NAME" "$PREFIX/current" || fail "linking $PREFIX/current failed"
# Keep the release just replaced; remove older ones.
for d in "$PREFIX/releases/"*; do
    [ -d "$d" ] || continue
    case "$d" in *.tmp) rm -rf "$d"; continue ;; esac
    r=$(cd "$d" && pwd -P)
    [ "$r" = "$DEST" ] && continue
    [ -n "$OLD" ] && [ "$r" = "$OLD" ] && continue
    echo "removing old release $d"; rm -rf "$d"
done
rm -rf "$PREFIX/incoming"

echo
echo "Installed autodiann server $VERSION in $PREFIX"
echo "  autodiann:   $PREFIX/current/autodiann"
echo "  proteomeio:  $PREFIX/current/proteomeio"
for name in $ENVS; do echo "  env $name: $PREFIX/envs/$name"; done
status done "done"
