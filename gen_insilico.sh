#!/bin/bash
# gen_insilico.sh — generate predicted spectral library from FASTA
# Called directly by autodiann.sh; not submitted as a separate Slurm job.
# Reads configuration from $AUTODIANN_ENV_FILE (set by autodiann.sh).
# Can also be run standalone: AUTODIANN_ENV_FILE=/path/to/diann_env.sh bash gen_insilico.sh

set -euo pipefail

# shellcheck source=/dev/null
source "$AUTODIANN_ENV_FILE"

ml load dia-nn/2.2.0

FASTA_ARGS="--fasta $FASTA"
for f in $EXTRA_FASTAS; do
    FASTA_ARGS="$FASTA_ARGS --fasta $f"
done

mkdir -p "$INSILICO_LIB_DIR"

# shellcheck disable=SC2086
diann-linux \
    $FASTA_ARGS \
    --qvalue "$QVALUE" \
    --out "$INSILICO_LIB_DIR/report-insilico.parquet" \
    --fasta-search \
    --predictor \
    --missed-cleavages "$MISSED_CLEAVAGES" \
    --var-mods "$VAR_MODS" \
    --min-pep-len "$MIN_PEP_LEN" \
    --max-pep-len "$MAX_PEP_LEN" \
    --min-pr-mz "$MIN_PR_MZ" \
    --max-pr-mz "$MAX_PR_MZ" \
    --min-pr-charge "$MIN_PR_CHARGE" \
    --max-pr-charge "$MAX_PR_CHARGE" \
    --min-fr-mz "$MIN_FR_MZ" \
    --max-fr-mz "$MAX_FR_MZ" \
    --threads "$THREADS" \
    --verbose 2 \
    --out-lib "$INSILICO_LIB_DIR/library-predict.parquet" \
    --gen-spec-lib \
    $MOD_FLAGS
