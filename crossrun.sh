#!/bin/bash
# crossrun.sh — manually trigger final MBR + quantitation for a running autodiann job
#
# Run from the same directory as autodiann.conf. The running autodiann job will
# detect the trigger on its next poll cycle, finish processing any files currently
# in flight, then proceed directly to final quantitation.
#
# This works regardless of whether TOTAL_FILES_EXPECTED has been reached, and
# overrides SKIP_FINAL_QUANT if that is set.
#
# Usage:
#   bash crossrun.sh
#   bash crossrun.sh /path/to/autodiann.conf

set -euo pipefail

CONF="${1:-${PWD}/autodiann.conf}"

if [[ ! -f "$CONF" ]]; then
    echo "ERROR: config file not found: $CONF" >&2
    echo "Run crossrun.sh from the directory containing autodiann.conf, or pass the path as an argument." >&2
    exit 1
fi

# shellcheck source=/dev/null
source "$CONF"

expand() { eval echo "$1"; }
OUT_DIR=$(expand "$OUT_DIR")
STATE_DIR="$OUT_DIR/.autodiann_state"
TRIGGER_FILE="$STATE_DIR/trigger_final"
PHASE_FILE="$STATE_DIR/phase"

if [[ ! -d "$STATE_DIR" ]]; then
    echo "ERROR: no autodiann state directory found at $STATE_DIR" >&2
    echo "Has autodiann.sh been started for this config?" >&2
    exit 1
fi

current_phase=$(cat "$PHASE_FILE" 2>/dev/null || echo "INIT")

case "$current_phase" in
    PROCESSING)
        touch "$TRIGGER_FILE"
        echo "Trigger written. autodiann will proceed to final quantitation after the current poll cycle."
        ;;
    FINAL)
        echo "Final quantitation is already running." >&2
        exit 1
        ;;
    DONE)
        echo "Pipeline is already complete." >&2
        exit 1
        ;;
    INIT|WAITING_FOR_PARAMS|OPT_RUNNING|WAITING_FOR_EMP|EMP_RUNNING)
        echo "WARNING: pipeline is in phase '$current_phase' — trigger will be picked up once PROCESSING begins."
        touch "$TRIGGER_FILE"
        ;;
    *)
        echo "ERROR: unrecognised pipeline phase '$current_phase'" >&2
        exit 1
        ;;
esac
