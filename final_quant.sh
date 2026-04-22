#!/bin/bash
# final_quant.sh — full cross-run MBR + quantitation matrices
# Called directly by autodiann.sh; not submitted as a separate Slurm job.
# Reads configuration from $AUTODIANN_ENV_FILE (set by autodiann.sh).
# $1: path to newline-delimited list of raw files

set -euo pipefail

# shellcheck source=/dev/null
source "$AUTODIANN_ENV_FILE"

ml load dia-nn/2.2.0

FILE_LIST="$1"

FILE_ARGS=""
while IFS= read -r f; do
    [[ -n "$f" ]] && FILE_ARGS="$FILE_ARGS --f $f"
done < "$FILE_LIST"

WINDOW_ARG=""
[[ -n "$SCAN_WINDOW" ]] && WINDOW_ARG="--window $SCAN_WINDOW"

MZ_ARG=""
[[ -n "$MZ_ERROR" ]] && MZ_ARG="--mass-acc $MZ_ERROR"

CONT_ARG=""
[[ -n "$CONT_QUANT_EXCLUDE" ]] && CONT_ARG="--cont-quant-exclude $CONT_QUANT_EXCLUDE"

mkdir -p "$OUT_DIR/final/temp"

# shellcheck disable=SC2086
diann-linux \
    $FILE_ARGS \
    --lib "$OUT_DIR/library-empirical.predicted.speclib" \
    --qvalue "$QVALUE" \
    --out "$OUT_DIR/final/report.parquet" \
    --temp "$OUT_DIR/final/temp" \
    --threads "$THREADS" \
    --verbose 2 \
    --matrices \
    $WINDOW_ARG \
    $MZ_ARG \
    $CONT_ARG \
    $MOD_FLAGS \
    --peptidoforms \
    --reanalyse \
    --use-quant \
    --rt-profiling
