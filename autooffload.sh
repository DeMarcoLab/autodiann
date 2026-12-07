#!/bin/bash
# autooffload.sh — poll a directory and copy stable files to a destination
#
# A file is considered stable when its size is unchanged between two consecutive
# polls and its mtime is at least FILE_STABLE_SECS old (autodiann's earlier criterion).
# A folder named *.d (Bruker timsTOF, or Agilent) is one acquisition: it is
# judged by the total size and newest mtime of the files inside, and copied as
# a whole under a temporary name, then renamed, so it never appears half-copied.
# Other folders are not copied.
#
# Usage:
#   bash autooffload.sh <dest>           # copies stable files from cwd to <dest>
#   bash autooffload.sh <src> <dest>     # copies stable files from <src> to <dest>
#
# Runs until interrupted (Ctrl-C). State is kept in <dest>/.autooffload_state/.

set -euo pipefail

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

POLL_INTERVAL=60      # seconds between directory scans
FILE_STABLE_SECS=60   # minimum mtime age for a file to be considered complete;
                      # set to at least POLL_INTERVAL to guarantee one stable-size check

# ---------------------------------------------------------------------------
# Arguments
# ---------------------------------------------------------------------------

if [[ $# -eq 1 ]]; then
    SRC="$PWD"
    DEST="$1"
elif [[ $# -eq 2 ]]; then
    SRC="$1"
    DEST="$2"
else
    echo "Usage: $(basename "$0") <dest>" >&2
    echo "       $(basename "$0") <src> <dest>" >&2
    exit 1
fi

SRC="$(realpath "$SRC")"
DEST="$(realpath -m "$DEST")"

if [[ ! -d "$SRC" ]]; then
    echo "ERROR: source directory not found: $SRC" >&2
    exit 1
fi

mkdir -p "$DEST"

# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

STATE_DIR="$DEST/.autooffload_state"
mkdir -p "$STATE_DIR"

COPIED_LIST="$STATE_DIR/copied_files.txt"
SIZE_SNAPSHOT="$STATE_DIR/file_sizes.txt"
touch "$COPIED_LIST" "$SIZE_SNAPSHOT"

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

# ---------------------------------------------------------------------------
# Stability check
# ---------------------------------------------------------------------------

# "<size> <mtime>" of file $1, or for a .d folder the total size and newest
# mtime of the files inside it.
item_state() {
    if [[ -d "$1" ]]; then
        find "$1" -type f -printf '%s %T@\n' 2>/dev/null | awk '
            { s += $1; t = int($2); if (t > m) m = t } END { print s + 0, m + 0 }'
    else
        stat -c '%s %Y' "$1" 2>/dev/null
    fi
}

get_stable_files() {
    local now f state size mtime age prev
    now=$(date +%s)
    local tmp
    tmp=$(mktemp "$STATE_DIR/.snapshot.XXXXXX")

    while IFS= read -r -d '' f; do
        state=$(item_state "$f") && [[ -n "$state" ]] || continue
        read -r size mtime <<<"$state"
        [[ $size -gt 0 ]] || continue
        age=$(( now - mtime ))

        printf '%s\t%s\n' "$f" "$state" >> "$tmp"

        prev=$(awk -F'\t' -v p="$f" '$1==p{print $2}' "$SIZE_SNAPSHOT")

        if [[ "$state" == "$prev" && $age -ge $FILE_STABLE_SECS ]]; then
            echo "$f"
        fi
    done < <(find "$SRC" -mindepth 1 -maxdepth 1 \( -type f -o -type d -name '*.d' \) -print0 | sort -z)

    mv "$tmp" "$SIZE_SNAPSHOT"
}

# Copy file or .d folder $1 into DEST. A folder goes to a hidden temporary
# name first and is renamed when complete (rsync does the same for files).
copy_item() {
    local f="$1" name part
    name=$(basename "$f")
    if [[ -d "$f" ]]; then
        part="$DEST/.$name.partial"
        rsync -a --partial "$f/" "$part/" || return 1
        rm -rf "${DEST:?}/$name"
        mv "$part" "$DEST/$name"
    else
        rsync -a --partial "$f" "$DEST/"
    fi
}

# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

trap 'log "Interrupted. Exiting."; exit 0' INT TERM

log "Starting. SRC=$SRC  DEST=$DEST"
log "POLL_INTERVAL=${POLL_INTERVAL}s  FILE_STABLE_SECS=${FILE_STABLE_SECS}s"

while true; do
    mapfile -t stable < <(get_stable_files)

    for f in "${stable[@]}"; do
        grep -qxF "$f" "$COPIED_LIST" && continue
        log "Copying $(basename "$f") ..."
        if copy_item "$f"; then
            echo "$f" >> "$COPIED_LIST"
            log "Done: $(basename "$f")"
        else
            log "WARNING: copy failed for $(basename "$f") — will retry next poll."
        fi
    done

    sleep "$POLL_INTERVAL"
done
