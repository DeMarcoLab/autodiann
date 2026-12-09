#!/bin/bash
# final_quant.sh — full cross-run quantitation matrices, optionally with
# match-between-runs (MBR).
# Called directly by autodiann.sh for the final report, and by the interim
# report's own Slurm job (interim_quant.sh) for interim reports.
# Reads configuration from $AUTODIANN_ENV_FILE (set by autodiann.sh).
# MBR is enabled when USE_MBR="true", or when USE_MBR is blank and
# USE_EMPIRICAL_FOR_RUNS="false" (i.e. the in silico library is used).
# Otherwise MBR is disabled.
# $1: path to newline-delimited list of raw files
# $2: env file (default: $AUTODIANN_ENV_FILE)
# $3: mode, "final" (default) or "interim". An interim run is the same
#     cross-run quantitation from the existing .quant files, but never uses MBR
#     and writes to OUT_DIR/interim/: outputs go to OUT_DIR/interim/.new/ first
#     and are moved into place one by one when DIA-NN succeeds, so a reader
#     never sees a half-written file.

set -euo pipefail

_env_file="${2:-${AUTODIANN_ENV_FILE:-}}"
: "${_env_file:?AUTODIANN_ENV_FILE not set — run via autodiann.sh, or export AUTODIANN_ENV_FILE=/path/to/.autodiann_state/diann_env.sh}"
# shellcheck source=/dev/null
source "$_env_file"
# An interim report runs as a smaller job of its own (interim_quant.sh).
THREADS="${AUTODIANN_THREADS:-$THREADS}"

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
MODE="${3:-final}"
case "$MODE" in
    final|interim) ;;
    *) echo "final_quant.sh: unknown mode '$MODE' (final or interim)" >&2; exit 2 ;;
esac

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
diann_cfg "$MODE" "$LIB_FOR_RUNS"

FASTA_ARGS=""
for _f in $FASTA $EXTRA_FASTAS; do
    FASTA_ARGS="$FASTA_ARGS --fasta $_f"
done
FASTA_ARGS="${FASTA_ARGS# }"

# Match-between-runs (MBR): controlled by USE_MBR if explicitly set
# ("true"/"false"); otherwise defaults to whether the in silico library is
# being used (USE_EMPIRICAL_FOR_RUNS="false").
if [[ -n "$USE_MBR" ]]; then
    use_mbr="$USE_MBR"
elif [[ "${USE_EMPIRICAL_FOR_RUNS:-false}" == "true" ]]; then
    use_mbr="false"
else
    use_mbr="true"
fi

# Interim reports are refreshed as runs arrive; MBR is kept for the final one.
[[ "$MODE" == "interim" ]] && use_mbr="false"

MBR_ARGS=""
[[ "$use_mbr" == "true" ]] && MBR_ARGS="--reanalyse --rt-profiling"

if [[ "$MODE" == "interim" ]]; then
    REPORT_DIR="$OUT_DIR/interim/.new"
    rm -rf "$REPORT_DIR"
else
    REPORT_DIR="$OUT_DIR/final"
fi
mkdir -p "$REPORT_DIR" "$OUT_DIR/runs/temp"

# shellcheck disable=SC2086
diann-linux \
    $FILE_ARGS \
    $FASTA_ARGS \
    --lib "$LIB_FOR_RUNS" \
    --qvalue "$QVALUE" \
    --out "$REPORT_DIR/report.parquet" \
    --temp "$OUT_DIR/runs/temp" \
    --threads "$THREADS" \
    --verbose 2 \
    --matrices \
    $WINDOW_ARG \
    $MZ_ARG \
    $MS1_ARG \
    $CONT_ARG \
    ${DIANN_CFG_ARGS[@]+"${DIANN_CFG_ARGS[@]}"} \
    --peptidoforms \
    --use-quant \
    $MBR_ARGS

# Publish the interim outputs. Each mv is an atomic rename within interim/;
# the report goes last, so whoever sees a new report also sees its matrices.
if [[ "$MODE" == "interim" ]]; then
    for _out in "$REPORT_DIR"/*; do
        [[ -e "$_out" && "$(basename "$_out")" != report.parquet ]] || continue
        mv -f "$_out" "$OUT_DIR/interim/"
    done
    mv -f "$REPORT_DIR/report.parquet" "$OUT_DIR/interim/report.parquet"
    rm -rf "$REPORT_DIR"
fi

# Explicit exit: prevents bash from reading this script file again after the
# long DIA-NN call, which can fail with ESTALE ("Stale file handle") if the
# script lives on NFS and was replaced/re-exported mid-run.
exit 0
