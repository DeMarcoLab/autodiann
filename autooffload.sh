#!/bin/bash
# autooffload.sh — poll a directory and copy stable files to a destination
#
# A file is considered stable when its size is unchanged between two consecutive
# polls and its mtime is at least FILE_STABLE_SECS old (autodiann's earlier criterion).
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

get_stable_files() {
    local now f size mtime age prev_size
    now=$(date +%s)
    local tmp
    tmp=$(mktemp "$STATE_DIR/.snapshot.XXXXXX")

    while IFS= read -r -d '' f; do
        size=$(stat -c %s "$f" 2>/dev/null) || continue
        [[ $size -gt 0 ]] || continue
        mtime=$(stat -c %Y "$f" 2>/dev/null) || continue
        age=$(( now - mtime ))

        printf '%s\t%s\n' "$f" "$size" >> "$tmp"

        prev_size=$(awk -F'\t' -v p="$f" '$1==p{print $2}' "$SIZE_SNAPSHOT")

        if [[ "$size" == "$prev_size" && $age -ge $FILE_STABLE_SECS ]]; then
            echo "$f"
        fi
    done < <(find "$SRC" -maxdepth 1 -type f -print0 | sort -z)

    mv "$tmp" "$SIZE_SNAPSHOT"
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
        if rsync -a --partial "$f" "$DEST/"; then
            echo "$f" >> "$COPIED_LIST"
            log "Done: $(basename "$f")"
        else
            log "WARNING: rsync failed for $(basename "$f") — will retry next poll."
        fi
    done

    sleep "$POLL_INTERVAL"
done
