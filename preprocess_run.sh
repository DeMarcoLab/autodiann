#!/bin/bash
# preprocess_run.sh — initial per-run search against the in silico library
# Called by autodiann.sh while waiting for enough files to build an empirical
# library. Writes .quant files to the shared temp dir ($OUT_DIR/temp) so that
# the subsequent gen_empirical.sh call can reuse them via --use-quant,
# avoiding re-searching raw data for files already processed here.
# No scan window or m/z error is applied (parameters not yet available).
# $1: path to raw file

set -euo pipefail

# shellcheck source=/dev/null
source "$AUTODIANN_ENV_FILE"

# ml is a shell function and is not inherited by bash subprocesses; re-init.
if ! command -v ml &>/dev/null; then
    for _mod_init in /usr/share/lmod/lmod/init/bash \
                     /usr/local/lmod/lmod/init/bash \
                     /etc/profile.d/modules.sh; do
        [[ -f "$_mod_init" ]] && { source "$_mod_init"; break; }
    done
fi
ml load dia-nn/2.2.0

RAW_FILE="$1"
STEM="$(basename "${RAW_FILE%.*}")"
FILE_OUT_DIR="$OUT_DIR/runs/$STEM"
mkdir -p "$FILE_OUT_DIR"
# Shared temp dir — quant files written here are picked up by gen_empirical.sh
mkdir -p "$OUT_DIR/temp"

WINDOW_ARG=""
[[ -n "$SCAN_WINDOW" ]] && WINDOW_ARG="--window $SCAN_WINDOW"

MZ_ARG=""
[[ -n "$MZ_ERROR" ]] && MZ_ARG="--mass-acc $MZ_ERROR"

CONT_ARG=""
[[ -n "$CONT_QUANT_EXCLUDE" ]] && CONT_ARG="--cont-quant-exclude $CONT_QUANT_EXCLUDE"

# shellcheck disable=SC2086
diann-linux \
    --f "$RAW_FILE" \
    --lib "$INSILICO_LIB_DIR/library-predict.predicted.speclib" \
    --qvalue "$QVALUE" \
    --out "$FILE_OUT_DIR/report-prequant.parquet" \
    --temp "$OUT_DIR/temp" \
    --threads "$THREADS" \
    --verbose 2 \
    $WINDOW_ARG \
    $MZ_ARG \
    $CONT_ARG \
    $MOD_FLAGS \
    --peptidoforms \
    --use-quant
