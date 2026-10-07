#!/bin/bash
# preprocess_run.sh — in silico pre-processing for a batch of raw files
# Accepts a newline-delimited file list as $1. All files are processed in a
# single DIA-NN call so the library is loaded only once. When the pipeline is
# caught up the list contains one file; when reprocessing after parameter
# optimisation it may contain many.
# Writes .quant files to $OUT_DIR/temp (shared) for reuse by gen_empirical.sh.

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

FILE_LIST="$1"

FILE_ARGS=""
while IFS= read -r f; do
    [[ -n "$f" ]] && FILE_ARGS="$FILE_ARGS --f $f"
done < "$FILE_LIST"

WINDOW_ARG=""
[[ -n "$SCAN_WINDOW" ]] && WINDOW_ARG="--window $SCAN_WINDOW"

MZ_ARG=""
[[ -n "$MZ_ERROR" ]] && MZ_ARG="--mass-acc $MZ_ERROR"

MS1_ARG=""
[[ -n "$MS1_ERROR" ]] && MS1_ARG="--mass-acc-ms1 $MS1_ERROR"

CONT_ARG=""
[[ -n "$CONT_QUANT_EXCLUDE" ]] && CONT_ARG="--cont-quant-exclude $CONT_QUANT_EXCLUDE"

# Multiplexing (SILAC / plexDIA) flags; empty unless MULTIPLEX=true.
# shellcheck source=multiplex_args.sh
source "$(dirname "${BASH_SOURCE[0]}")/multiplex_args.sh"
multiplex_args "$INSILICO_LIB_DIR/library-predict.predicted.speclib"

mkdir -p "$OUT_DIR/temp"

# shellcheck disable=SC2086
diann-linux \
    $FILE_ARGS \
    --lib "$INSILICO_LIB_DIR/library-predict.predicted.speclib" \
    --qvalue "$QVALUE" \
    --out "$OUT_DIR/preprocess_report.parquet" \
    --temp "$OUT_DIR/temp" \
    --threads "$THREADS" \
    --verbose 2 \
    $WINDOW_ARG \
    $MZ_ARG \
    $MS1_ARG \
    $CONT_ARG \
    $MOD_FLAGS \
    ${MPLEX_ARGS[@]+"${MPLEX_ARGS[@]}"} \
    --peptidoforms \
    --use-quant

# Explicit exit: prevents bash from reading this script file again after the
# long DIA-NN call, which can fail with ESTALE ("Stale file handle") if the
# script lives on NFS and was replaced/re-exported mid-run.
exit 0
