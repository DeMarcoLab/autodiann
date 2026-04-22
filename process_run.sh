#!/bin/bash
# process_run.sh — search a single raw file against the empirical library
# Called directly by autodiann.sh; not submitted as a separate Slurm job.
# No MBR (--reanalyse), no quantitation matrices.
# Reads configuration from $AUTODIANN_ENV_FILE (set by autodiann.sh).
# $1: path to raw file

set -euo pipefail

# shellcheck source=/dev/null
source "$AUTODIANN_ENV_FILE"

ml load dia-nn/2.2.0

RAW_FILE="$1"
STEM="$(basename "${RAW_FILE%.*}")"
FILE_OUT_DIR="$OUT_DIR/runs/$STEM"
mkdir -p "$FILE_OUT_DIR/temp"

WINDOW_ARG=""
[[ -n "$SCAN_WINDOW" ]] && WINDOW_ARG="--window $SCAN_WINDOW"

MZ_ARG=""
[[ -n "$MZ_ERROR" ]] && MZ_ARG="--mass-acc $MZ_ERROR"

CONT_ARG=""
[[ -n "$CONT_QUANT_EXCLUDE" ]] && CONT_ARG="--cont-quant-exclude $CONT_QUANT_EXCLUDE"

# shellcheck disable=SC2086
diann-linux \
    --f "$RAW_FILE" \
    --lib "$OUT_DIR/library-empirical.predicted.speclib" \
    --qvalue "$QVALUE" \
    --out "$FILE_OUT_DIR/report.parquet" \
    --temp "$FILE_OUT_DIR/temp" \
    --threads "$THREADS" \
    --verbose 2 \
    $WINDOW_ARG \
    $MZ_ARG \
    $CONT_ARG \
    $MOD_FLAGS \
    --peptidoforms \
    --use-quant
