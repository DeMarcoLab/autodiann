#!/bin/bash
# gen_insilico.sh — generate predicted spectral library from FASTA
# Called directly by autodiann.sh; not submitted as a separate Slurm job.
# Reads configuration from $AUTODIANN_ENV_FILE (set by autodiann.sh).
# Can also be run standalone: AUTODIANN_ENV_FILE=/path/to/diann_env.sh bash gen_insilico.sh

set -euo pipefail

# shellcheck source=/dev/null
source "$AUTODIANN_ENV_FILE"

# The QC standards' library (autodiann.sh prepare_qc_library): another FASTA
# and folder, same digest settings and contaminants.
if [[ -n "${QC_LIB_FASTA:-}" ]]; then
    FASTA="$QC_LIB_FASTA"
    INSILICO_LIB_DIR="$QC_LIB_DIR"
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

FASTA_ARGS=""
for f in $FASTA $EXTRA_FASTAS; do
    FASTA_ARGS="$FASTA_ARGS --fasta $f"
done
FASTA_ARGS="${FASTA_ARGS# }"

CUT_ARG=""
[[ -n "$ENZYME" ]] && CUT_ARG="--cut $ENZYME"

mkdir -p "$INSILICO_LIB_DIR"

# Modification flags via a --cfg file (no multiplexing: the library stays
# label-free).
# shellcheck source=diann_cfg.sh
source "$(dirname "${BASH_SOURCE[0]}")/diann_cfg.sh"
diann_cfg insilico_gen

# shellcheck disable=SC2086
diann-linux \
    $FASTA_ARGS \
    --qvalue "$QVALUE" \
    --out "$INSILICO_LIB_DIR/report-insilico.parquet" \
    --fasta-search \
    --predictor \
    --missed-cleavages "$MISSED_CLEAVAGES" \
    $CUT_ARG \
    --var-mods "$VAR_MODS" \
    --min-pep-len "$MIN_PEP_LEN" \
    --max-pep-len "$MAX_PEP_LEN" \
    --min-pr-mz "$MIN_PR_MZ" \
    --max-pr-mz "$MAX_PR_MZ" \
    --min-pr-charge "${LIB_MIN_PR_CHARGE:-$MIN_PR_CHARGE}" \
    --max-pr-charge "$MAX_PR_CHARGE" \
    --min-fr-mz "$MIN_FR_MZ" \
    --max-fr-mz "$MAX_FR_MZ" \
    --threads "$THREADS" \
    --verbose 2 \
    --out-lib "$INSILICO_LIB_DIR/library-predict.parquet" \
    --gen-spec-lib \
    ${DIANN_CFG_ARGS[@]+"${DIANN_CFG_ARGS[@]}"}

# Record the settings that decide whether this library suits an instrument
# (autodiann checks the charge range for timsTOF data).
{
    echo "# Written by gen_insilico.sh on $(date '+%Y-%m-%dT%H:%M:%S%z')"
    echo "min_pr_charge=${LIB_MIN_PR_CHARGE:-$MIN_PR_CHARGE}"
    echo "fasta=$FASTA${EXTRA_FASTAS:+ $EXTRA_FASTAS}"
    echo "max_pr_charge=$MAX_PR_CHARGE"
    echo "instrument=$(cat "$OUT_DIR/.autodiann_state/instrument" 2>/dev/null || echo "${INSTRUMENT:-auto}")"
} > "$INSILICO_LIB_DIR/library-predict.settings"

# Explicit exit: prevents bash from reading this script file again after the
# long DIA-NN call, which can fail with ESTALE ("Stale file handle") if the
# script lives on NFS and was replaced/re-exported mid-run.
exit 0
