#!/bin/bash
# final_quant.sh — full cross-run quantitation matrices, optionally with
# match-between-runs (MBR).
# Called directly by autodiann.sh; not submitted as a separate Slurm job.
# Reads configuration from $AUTODIANN_ENV_FILE (set by autodiann.sh).
# MBR is enabled when USE_MBR="true", or when USE_MBR is blank and
# USE_EMPIRICAL_FOR_RUNS="false" (i.e. the in silico library is used).
# Otherwise MBR is disabled.
# $1: path to newline-delimited list of raw files

set -euo pipefail

_env_file="${2:-${AUTODIANN_ENV_FILE:-}}"
: "${_env_file:?AUTODIANN_ENV_FILE not set — run via autodiann.sh, or export AUTODIANN_ENV_FILE=/path/to/.autodiann_state/diann_env.sh}"
# shellcheck source=/dev/null
source "$_env_file"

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
multiplex_args "$LIB_FOR_RUNS"

FASTA_ARGS="--fasta $FASTA"
for _f in $EXTRA_FASTAS; do
    FASTA_ARGS="$FASTA_ARGS --fasta $_f"
done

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

MBR_ARGS=""
[[ "$use_mbr" == "true" ]] && MBR_ARGS="--reanalyse --rt-profiling"

mkdir -p "$OUT_DIR/final" "$OUT_DIR/runs/temp"

# shellcheck disable=SC2086
diann-linux \
    $FILE_ARGS \
    $FASTA_ARGS \
    --lib "$LIB_FOR_RUNS" \
    --qvalue "$QVALUE" \
    --out "$OUT_DIR/final/report.parquet" \
    --temp "$OUT_DIR/runs/temp" \
    --threads "$THREADS" \
    --verbose 2 \
    --matrices \
    $WINDOW_ARG \
    $MZ_ARG \
    $MS1_ARG \
    $CONT_ARG \
    $MOD_FLAGS \
    ${MPLEX_ARGS[@]+"${MPLEX_ARGS[@]}"} \
    --peptidoforms \
    --use-quant \
    $MBR_ARGS

# Explicit exit: prevents bash from reading this script file again after the
# long DIA-NN call, which can fail with ESTALE ("Stale file handle") if the
# script lives on NFS and was replaced/re-exported mid-run.
exit 0
