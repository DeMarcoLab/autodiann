#!/bin/bash
# gen_empirical.sh — generate empirical spectral library from first-pass runs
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

CONT_ARG=""
[[ -n "$CONT_QUANT_EXCLUDE" ]] && CONT_ARG="--cont-quant-exclude $CONT_QUANT_EXCLUDE"

mkdir -p "$OUT_DIR/temp"

# shellcheck disable=SC2086
diann-linux \
    $FILE_ARGS \
    --lib "$INSILICO_LIB_DIR/library-predict.predicted.speclib" \
    --qvalue "$QVALUE" \
    --out "$OUT_DIR/report-empirical.parquet" \
    --out-lib "$OUT_DIR/library-empirical.parquet" \
    --temp "$OUT_DIR/temp" \
    --threads "$THREADS" \
    --verbose 2 \
    --gen-spec-lib \
    $CONT_ARG \
    $MOD_FLAGS \
    --peptidoforms \
    --reanalyse \
    --use-quant \
    --rt-profiling
