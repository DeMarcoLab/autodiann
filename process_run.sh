#!/bin/bash
# process_run.sh — post-empirical processing for a batch of raw files
# Accepts a newline-delimited file list as $1. All files are processed in a
# single DIA-NN call so the library is loaded only once. When the pipeline is
# caught up the list contains one file; when reprocessing after empirical
# library generation it may contain many.
# No MBR (--reanalyse), no quantitation matrices.
#
# Optional environment (QC standards searched with a library of their own):
#   RUN_LIB          library instead of LIB_FOR_RUNS
#   RUN_OUT          output folder instead of $OUT_DIR/runs (report + temp/)
#   RUN_LABEL_FREE=1 no multiplexing flags

set -euo pipefail

# shellcheck source=/dev/null
source "$AUTODIANN_ENV_FILE"

LIB_FOR_RUNS="${RUN_LIB:-$LIB_FOR_RUNS}"
RUN_OUT="${RUN_OUT:-$OUT_DIR/runs}"
CFG_STEP=process
if [[ "${RUN_LABEL_FREE:-}" == "1" ]]; then
    MULTIPLEX=false
    CFG_STEP=process_qc
fi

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

# Modification and multiplexing (SILAC / plexDIA) flags, via a --cfg file.
# shellcheck source=diann_cfg.sh
source "$(dirname "${BASH_SOURCE[0]}")/diann_cfg.sh"
diann_cfg "$CFG_STEP" "$LIB_FOR_RUNS"

mkdir -p "$RUN_OUT/temp"

# shellcheck disable=SC2086
diann-linux \
    $FILE_ARGS \
    --lib "$LIB_FOR_RUNS" \
    --qvalue "$QVALUE" \
    --out "$RUN_OUT/report.parquet" \
    --temp "$RUN_OUT/temp" \
    --threads "$THREADS" \
    --verbose 2 \
    $WINDOW_ARG \
    $MZ_ARG \
    $MS1_ARG \
    $CONT_ARG \
    ${DIANN_CFG_ARGS[@]+"${DIANN_CFG_ARGS[@]}"} \
    --peptidoforms \
    --use-quant
# No --reanalyse (MBR), no --matrices

# Explicit exit: prevents bash from reading this script file again after the
# long DIA-NN call, which can fail with ESTALE ("Stale file handle") if the
# script lives on NFS and was replaced/re-exported mid-run.
exit 0
