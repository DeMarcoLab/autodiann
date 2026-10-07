#!/bin/bash
# opt_params.sh — parameter optimisation run
# Searches the largest PARAM_OPT_MIN_FILES raw files with --unrelated-runs to
# determine optimal scan window and mass accuracy for this experiment.
# Does NOT save .quant files (no --use-quant); the output report is not used
# downstream. autodiann.sh parses "Averaged recommended settings" from the log
# (captured via tee) to set SCAN_WINDOW and MZ_ERROR before any other step.
# $1: path to newline-delimited file list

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

CONT_ARG=""
[[ -n "$CONT_QUANT_EXCLUDE" ]] && CONT_ARG="--cont-quant-exclude $CONT_QUANT_EXCLUDE"

# Multiplexing (SILAC / plexDIA) flags; empty unless MULTIPLEX=true.
# shellcheck source=multiplex_args.sh
source "$(dirname "${BASH_SOURCE[0]}")/multiplex_args.sh"
multiplex_args "$INSILICO_LIB_DIR/library-predict.predicted.speclib"

# Separate temp dir; quants written here (if any) are not used downstream.
mkdir -p "$OUT_DIR/.opt_params_temp"

# shellcheck disable=SC2086
diann-linux \
    $FILE_ARGS \
    --lib "$INSILICO_LIB_DIR/library-predict.predicted.speclib" \
    --qvalue "$QVALUE" \
    --out "$OUT_DIR/opt_params_report.parquet" \
    --temp "$OUT_DIR/.opt_params_temp" \
    --threads "$THREADS" \
    --verbose 2 \
    --individual-mass-acc \
    --individual-windows \
    $CONT_ARG \
    $MOD_FLAGS \
    ${MPLEX_ARGS[@]+"${MPLEX_ARGS[@]}"} \
    --peptidoforms
# No --use-quant: this run's quant files are intentionally discarded.
# No --gen-spec-lib, --out-lib, --reanalyse, --matrices.

# Explicit exit: prevents bash from reading this script file again after the
# long DIA-NN call, which can fail with ESTALE ("Stale file handle") if the
# script lives on NFS and was replaced/re-exported mid-run.
exit 0
