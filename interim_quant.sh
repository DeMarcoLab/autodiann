#!/bin/bash
# interim_quant.sh — one interim report, as a Slurm job of its own.
#
# Submitted by autodiann.sh (submit_interim) so per-run searching carries on
# while the report is made; never run by hand. Makes the interim cross-run
# report from the .quant files of the runs in .autodiann_state/
# interim_files.txt (final_quant.sh ... interim: no MBR, outputs published
# atomically to OUT_DIR/interim/), then runs the on_interim/ follow-ups.
#
# Progress goes to .autodiann_state/interim_status.json, which autodiann.sh
# and autodiann-ui read (this job never writes status.json, which belongs to
# the main job):
#   {"state": "queued"|"running"|"idle"|"failed"|"cancelled", "job_id": "...", "files": N,
#    "started_at": "...", "finished_at": "..."}
#
# $1: the run's .autodiann_state directory
# Environment (from autodiann.sh): AUTODIANN_ENV_FILE, AUTODIANN_SCRIPT_DIR,
# AUTODIANN_THREADS (DIA-NN threads for this job).

set -uo pipefail

STATE_DIR="${1:?usage: interim_quant.sh STATE_DIR}"
SCRIPT_DIR="${AUTODIANN_SCRIPT_DIR:?AUTODIANN_SCRIPT_DIR not set}"
: "${AUTODIANN_ENV_FILE:?AUTODIANN_ENV_FILE not set}"
# shellcheck source=/dev/null
source "$AUTODIANN_ENV_FILE"

LIST="$STATE_DIR/interim_files.txt"
STATUS="$STATE_DIR/interim_status.json"
JOB="${SLURM_JOB_ID:-}"
N=$(( $(wc -l < "$LIST") ))
STARTED=$(date '+%Y-%m-%dT%H:%M:%S%z')

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

# set_state <state> [finished_at]
set_state() {
    local tmp="$STATUS.tmp.$$"
    printf '{"state": "%s", "job_id": "%s", "files": %d, "started_at": "%s", "finished_at": "%s"}\n' \
        "$1" "$JOB" "$N" "$STARTED" "${2:-}" > "$tmp" && mv -f "$tmp" "$STATUS"
}

# A cancelled job (by autodiann.sh when it stops, scancel or the time limit)
# leaves no half-published report.
trap 'rm -rf "$OUT_DIR/interim/.new"; set_state cancelled "$(date "+%Y-%m-%dT%H:%M:%S%z")"; exit 143' TERM INT

set_state running
log "Interim quantitation: $N files (no MBR), $AUTODIANN_THREADS threads"

if bash "$SCRIPT_DIR/final_quant.sh" "$LIST" "$AUTODIANN_ENV_FILE" interim; then
    now=$(date '+%Y-%m-%dT%H:%M:%S%z')
    echo "$N" > "$STATE_DIR/interim_n"
    echo "$now" > "$STATE_DIR/interim_updated_at"
    cp "$LIST" "$STATE_DIR/interim_report_files.txt.tmp" \
        && mv -f "$STATE_DIR/interim_report_files.txt.tmp" "$STATE_DIR/interim_report_files.txt"
    set_state idle "$now"
    log "Interim report updated: $OUT_DIR/interim/report.parquet ($N files)"

    # Follow-ups (live analysis, inspection). They queue jobs of their own, so
    # this job's Slurm variables, which sbatch would inherit, are removed. A
    # failure is logged and otherwise ignored; they run again next time.
    for f in "$STATE_DIR"/on_interim/*.sh; do
        [[ -f "$f" ]] || continue
        log "Running follow-up $(basename "$f")"
        ( for _v in $(compgen -e); do
              case "$_v" in SLURM_*|SBATCH_*) unset "$_v" ;; esac
          done
          bash "$f" ) 2>&1 \
            || log "WARNING: follow-up $(basename "$f") failed (runs again after the next interim report)"
    done
    exit 0
fi

rm -rf "$OUT_DIR/interim/.new"
set_state failed "$(date '+%Y-%m-%dT%H:%M:%S%z')"
log "WARNING: interim quantitation failed ($N files)"
exit 1
