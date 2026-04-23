#!/bin/bash
# autodiann.sh — automated DIA-NN pipeline for streaming MS acquisitions
#
# Run directly (not via sbatch). Reads CPUS / MEM_PER_CPU / TIME_LIMIT from
# autodiann.conf and re-submits itself as a Slurm job with those resources.
# All pipeline steps then run sequentially within that single allocation.
#
# Workflow:
#   1. (Optional) Generate in silico predicted library from FASTA
#   2. Accumulate raw files; once EMP_LIB_MIN_FILES reached, generate
#      empirical library using the largest EMP_LIB_MIN_FILES files by size,
#      and infer scan window / m/z error from its log
#   3. Process every file (including pre-empirical ones) sequentially —
#      no MBR, no quantitation matrices
#   4. When TOTAL_FILES_EXPECTED stable files present (or crossrun.sh is run),
#      run final MBR + quantitation and exit
#
# Usage (from the directory containing autodiann.conf):
#   bash autodiann/autodiann.sh
#   bash autodiann/autodiann.sh /path/to/autodiann.conf

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONF="${1:-${SLURM_SUBMIT_DIR:-$PWD}/autodiann.conf}"

if [[ ! -f "$CONF" ]]; then
    echo "ERROR: config file not found: $CONF" >&2
    exit 1
fi

# shellcheck source=/dev/null
source "$CONF"

# ---------------------------------------------------------------------------
# Resolve ~ in paths
# ---------------------------------------------------------------------------
expand() { eval echo "$1"; }

FASTA=$(expand "$FASTA")
INSILICO_LIB_DIR=$(expand "$INSILICO_LIB_DIR")
RAW_DIR=$(expand "$RAW_DIR")
OUT_DIR=$(expand "$OUT_DIR")

EXTRA_FASTAS_EXP=""
for _f in ${EXTRA_FASTAS:-}; do
    EXTRA_FASTAS_EXP="$EXTRA_FASTAS_EXP $(expand "$_f")"
done
EXTRA_FASTAS="${EXTRA_FASTAS_EXP# }"

# ---------------------------------------------------------------------------
# Self-submission: if not already inside a Slurm job, re-exec via sbatch
# using the resource parameters from the config file.
# ---------------------------------------------------------------------------

if [[ -z "${SLURM_JOB_ID:-}" ]]; then
    CPUS="${CPUS:-40}"
    MEM_PER_CPU="${MEM_PER_CPU:-8g}"
    TIME_LIMIT="${TIME_LIMIT:-7-00:00:00}"
    SLURM_PARTITION="${SLURM_PARTITION:-research}"
    mkdir -p "$OUT_DIR"
    echo "Submitting autodiann job (${CPUS} CPUs, ${MEM_PER_CPU}/CPU, time ${TIME_LIMIT})..."
    exec sbatch \
        --job-name=autodiann \
        --partition="$SLURM_PARTITION" \
        --cpus-per-task="$CPUS" \
        --mem-per-cpu="$MEM_PER_CPU" \
        --time="$TIME_LIMIT" \
        --output="$OUT_DIR/autodiann_%j.log" \
        --error="$OUT_DIR/autodiann_%j.log" \
        --export="ALL,AUTODIANN_SCRIPT_DIR=$SCRIPT_DIR" \
        "$0" "$CONF"
fi

# Inside a Slurm job BASH_SOURCE[0] resolves to the spool copy of this script,
# not the original location. Use the path captured at submission time instead.
SCRIPT_DIR="${AUTODIANN_SCRIPT_DIR:-$SCRIPT_DIR}"

# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------

GENERATE_INSILICO="${GENERATE_INSILICO:-false}"
USE_INSILICO_FOR_RUNS="${USE_INSILICO_FOR_RUNS:-false}"
SKIP_FINAL_QUANT="${SKIP_FINAL_QUANT:-false}"
RERUN_FINAL_ONLY="${RERUN_FINAL_ONLY:-false}"
EMP_LIB_MIN_FILES="${EMP_LIB_MIN_FILES:-6}"
TOTAL_FILES_EXPECTED="${TOTAL_FILES_EXPECTED:-24}"
POLL_INTERVAL="${POLL_INTERVAL:-120}"
QVALUE="${QVALUE:-0.01}"
MIN_PEP_LEN="${MIN_PEP_LEN:-7}"
MAX_PEP_LEN="${MAX_PEP_LEN:-52}"
MIN_PR_MZ="${MIN_PR_MZ:-300}"
MAX_PR_MZ="${MAX_PR_MZ:-1800}"
MIN_PR_CHARGE="${MIN_PR_CHARGE:-1}"
MAX_PR_CHARGE="${MAX_PR_CHARGE:-4}"
MIN_FR_MZ="${MIN_FR_MZ:-200}"
MAX_FR_MZ="${MAX_FR_MZ:-1800}"
MISSED_CLEAVAGES="${MISSED_CLEAVAGES:-2}"
VAR_MODS="${VAR_MODS:-5}"
MOD_FLAGS="${MOD_FLAGS:-}"
SCAN_WINDOW="${SCAN_WINDOW:-}"
MZ_ERROR="${MZ_ERROR:-}"
CONT_QUANT_EXCLUDE="${CONT_QUANT_EXCLUDE:-}"
WHITELIST="${WHITELIST:-}"
BLACKLIST="${BLACKLIST:-}"
FILE_STABLE_SECS="${FILE_STABLE_SECS:-120}"
SLURM_PARTITION="${SLURM_PARTITION:-research}"
LIB_FOR_RUNS=""   # set after empirical library generation

# Threads: 2× the CPUs allocated to this job, unless overridden in config.
THREADS="${THREADS_OVERRIDE:-$((SLURM_CPUS_PER_TASK * 2))}"

# ---------------------------------------------------------------------------
# State directory and files
# ---------------------------------------------------------------------------

STATE_DIR="$OUT_DIR/.autodiann_state"
mkdir -p "$STATE_DIR"

PREPROCESS_LIST="$STATE_DIR/preprocess_files.txt"  # pre-processed with in silico lib
PROCESSED_LIST="$STATE_DIR/processed_files.txt"    # processed post-empirical library
SIZE_SNAPSHOT="$STATE_DIR/file_sizes.txt"
TRIGGER_FILE="$STATE_DIR/trigger_final"
touch "$PREPROCESS_LIST" "$PROCESSED_LIST" "$SIZE_SNAPSHOT"

STATE_FILE="$STATE_DIR/phase"

# ---------------------------------------------------------------------------
# Env file — sourced by helper scripts. Re-written after any variable update.
# ---------------------------------------------------------------------------

ENV_FILE="$STATE_DIR/diann_env.sh"
export AUTODIANN_ENV_FILE="$ENV_FILE"
export THREADS

write_env_file() {
    cat > "$ENV_FILE" <<EOF
FASTA='$FASTA'
EXTRA_FASTAS='$EXTRA_FASTAS'
CONT_QUANT_EXCLUDE='$CONT_QUANT_EXCLUDE'
INSILICO_LIB_DIR='$INSILICO_LIB_DIR'
OUT_DIR='$OUT_DIR'
LIB_FOR_RUNS='$LIB_FOR_RUNS'
QVALUE='$QVALUE'
MIN_PEP_LEN='$MIN_PEP_LEN'
MAX_PEP_LEN='$MAX_PEP_LEN'
MIN_PR_MZ='$MIN_PR_MZ'
MAX_PR_MZ='$MAX_PR_MZ'
MIN_PR_CHARGE='$MIN_PR_CHARGE'
MAX_PR_CHARGE='$MAX_PR_CHARGE'
MIN_FR_MZ='$MIN_FR_MZ'
MAX_FR_MZ='$MAX_FR_MZ'
MISSED_CLEAVAGES='$MISSED_CLEAVAGES'
VAR_MODS='$VAR_MODS'
MOD_FLAGS='$MOD_FLAGS'
SCAN_WINDOW='$SCAN_WINDOW'
MZ_ERROR='$MZ_ERROR'
THREADS='$THREADS'
EOF
}

write_env_file

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

# ---------------------------------------------------------------------------
# File filtering and stability
# ---------------------------------------------------------------------------

file_is_valid() {
    local name
    name="$(basename "$1")"
    [[ "$name" =~ \.(raw|mzML|mzml|d)$ ]] || return 1

    if [[ -n "$WHITELIST" ]]; then
        for pat in $WHITELIST; do
            [[ "$name" == *"$pat"* ]] && return 0
        done
        return 1
    fi

    if [[ -n "$BLACKLIST" ]]; then
        for pat in $BLACKLIST; do
            [[ "$name" == *"$pat"* ]] && return 1
        done
    fi

    return 0
}

get_valid_files() {
    while IFS= read -r -d '' f; do
        file_is_valid "$f" && echo "$f"
    done < <(find "$RAW_DIR" -maxdepth 1 -type f \( \
        -name "*.raw" -o -name "*.mzML" -o -name "*.mzml" -o -name "*.d" \
    \) -print0 | sort -z)
}

# Emit only files whose size is non-zero, unchanged since the previous poll,
# and whose mtime is at least FILE_STABLE_SECS old. Updates SIZE_SNAPSHOT.
get_stable_files() {
    local now f size mtime age prev_size
    now=$(date +%s)
    local tmp
    tmp=$(mktemp "$STATE_DIR/.snapshot.XXXXXX")

    while IFS= read -r f; do
        size=$(stat -c %s "$f" 2>/dev/null) || continue
        [[ $size -gt 0 ]] || continue
        mtime=$(stat -c %Y "$f" 2>/dev/null) || continue
        age=$(( now - mtime ))

        printf '%s\t%s\n' "$f" "$size" >> "$tmp"

        prev_size=$(awk -F'\t' -v p="$f" '$1==p{print $2}' "$SIZE_SNAPSHOT")

        if [[ "$size" == "$prev_size" && $age -ge $FILE_STABLE_SECS ]]; then
            echo "$f"
        fi
    done < <(get_valid_files)

    mv "$tmp" "$SIZE_SNAPSHOT"
}

# Return the top-N stable files by descending file size.
top_n_by_size() {
    local n="$1"
    shift
    # $@ is the list of files
    for f in "$@"; do
        size=$(stat -c %s "$f" 2>/dev/null) || continue
        printf '%s\t%s\n' "$size" "$f"
    done | sort -rn | head -n "$n" | cut -f2
}

# ---------------------------------------------------------------------------
# Parameter inference from empirical library log
# ---------------------------------------------------------------------------

infer_params_from_log() {
    local logfile="$STATE_DIR/empirical.log"
    [[ -f "$logfile" ]] || return 0

    if [[ -z "$SCAN_WINDOW" ]]; then
        local sw
        sw=$(grep -oP 'Scan window radius set to \K[0-9]+' "$logfile" 2>/dev/null | tail -1)
        if [[ -n "$sw" ]]; then
            SCAN_WINDOW="$sw"
            log "Inferred SCAN_WINDOW=$SCAN_WINDOW from empirical log"
        fi
    fi

    if [[ -z "$MZ_ERROR" ]]; then
        local me
        me=$(grep -oP 'Recommended MS2 mass accuracy: \K[0-9.]+' "$logfile" 2>/dev/null | tail -1)
        if [[ -n "$me" ]]; then
            MZ_ERROR="$me"
            log "Inferred MZ_ERROR=$MZ_ERROR from empirical log"
        fi
    fi
}

# Set LIB_FOR_RUNS based on USE_INSILICO_FOR_RUNS flag.
resolve_lib_for_runs() {
    if [[ "$USE_INSILICO_FOR_RUNS" == "true" ]]; then
        LIB_FOR_RUNS="$INSILICO_LIB_DIR/library-predict.predicted.speclib"
        log "USE_INSILICO_FOR_RUNS=true: per-run and final steps will use in silico library"
    else
        LIB_FOR_RUNS="$OUT_DIR/library-empirical.predicted.speclib"
    fi
}

# ---------------------------------------------------------------------------
# Phase management
# ---------------------------------------------------------------------------

get_phase() { cat "$STATE_FILE" 2>/dev/null || echo "INIT"; }
set_phase() { echo "$1" > "$STATE_FILE"; log "Phase → $1"; }

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

log "autodiann.sh starting. Config: $CONF"
log "RAW_DIR=$RAW_DIR  OUT_DIR=$OUT_DIR  THREADS=$THREADS"
mkdir -p "$OUT_DIR"

# ---- RERUN_FINAL_ONLY override ---------------------------------------------
# Skip all earlier phases and jump straight to FINAL. Infer parameters from
# the existing empirical log if SCAN_WINDOW / MZ_ERROR not set in config.

if [[ "$RERUN_FINAL_ONLY" == "true" ]]; then
    log "RERUN_FINAL_ONLY=true: jumping directly to final MBR + quantitation."
    infer_params_from_log
    resolve_lib_for_runs
    # Rebuild PROCESSED_LIST from all currently-valid files so the final step
    # includes any files that were not tracked in a prior run.
    get_valid_files > "$PROCESSED_LIST"
    write_env_file
    set_phase "FINAL"
fi

# ---- INIT ------------------------------------------------------------------

if [[ "$(get_phase)" == "INIT" ]]; then
    if [[ "$GENERATE_INSILICO" == "true" ]]; then
        log "Running in silico library generation..."
        bash "$SCRIPT_DIR/gen_insilico.sh"
    else
        PREDICTED_LIB="$INSILICO_LIB_DIR/library-predict.predicted.speclib"
        if [[ ! -f "$PREDICTED_LIB" ]]; then
            log "ERROR: GENERATE_INSILICO=false but predicted library not found: $PREDICTED_LIB" >&2
            exit 1
        fi
        log "Using existing in silico library: $PREDICTED_LIB"
    fi
    set_phase "WAITING_FOR_EMP"
fi

# ---- Main polling loop -----------------------------------------------------

while true; do
    phase=$(get_phase)

    case "$phase" in

    # -----------------------------------------------------------------------
    WAITING_FOR_EMP)
        # Single get_stable_files call updates SIZE_SNAPSHOT for this poll.
        mapfile -t stable_files < <(get_stable_files)

        # Pre-process new stable files with the in silico library, writing
        # .quant files to the shared $OUT_DIR/temp so gen_empirical.sh can
        # reuse them via --use-quant.
        for f in "${stable_files[@]}"; do
            grep -qxF "$f" "$PREPROCESS_LIST" && continue
            log "Pre-processing (in silico): $(basename "$f")"
            bash "$SCRIPT_DIR/preprocess_run.sh" "$f"
            echo "$f" >> "$PREPROCESS_LIST"
        done

        n_stable="${#stable_files[@]}"
        log "WAITING_FOR_EMP: $n_stable / $EMP_LIB_MIN_FILES stable files pre-processed."

        if [[ $n_stable -ge $EMP_LIB_MIN_FILES ]]; then
            EMP_FILE_LIST="$STATE_DIR/emp_files.txt"
            if [[ $n_stable -gt $EMP_LIB_MIN_FILES ]]; then
                log "Selecting top $EMP_LIB_MIN_FILES files by size from $n_stable available."
                mapfile -t emp_files < <(top_n_by_size "$EMP_LIB_MIN_FILES" "${stable_files[@]}")
            else
                emp_files=("${stable_files[@]}")
            fi
            printf '%s\n' "${emp_files[@]}" > "$EMP_FILE_LIST"

            set_phase "EMP_RUNNING"
            log "Running empirical library generation (${#emp_files[@]} files, reusing available .quant files)..."
            bash "$SCRIPT_DIR/gen_empirical.sh" "$EMP_FILE_LIST" \
                2>&1 | tee "$STATE_DIR/empirical.log"

            infer_params_from_log
            resolve_lib_for_runs
            write_env_file
            set_phase "PROCESSING"
            continue
        fi
        ;;

    # -----------------------------------------------------------------------
    EMP_RUNNING)
        # Reached on restart: empirical generation was interrupted mid-run.
        # Re-run it using the file list saved before the previous attempt.
        EMP_FILE_LIST="$STATE_DIR/emp_files.txt"
        if [[ ! -f "$EMP_FILE_LIST" ]]; then
            log "WARNING: EMP_RUNNING phase but emp_files.txt missing; resetting to WAITING_FOR_EMP."
            set_phase "WAITING_FOR_EMP"
            continue
        fi
        log "Restarting empirical library generation (reusing available .quant files)..."
        bash "$SCRIPT_DIR/gen_empirical.sh" "$EMP_FILE_LIST" \
            2>&1 | tee "$STATE_DIR/empirical.log"
        infer_params_from_log
        resolve_lib_for_runs
        write_env_file
        set_phase "PROCESSING"
        continue
        ;;

    # -----------------------------------------------------------------------
    PROCESSING)
        # Single call to get_stable_files updates SIZE_SNAPSHOT for this poll.
        mapfile -t stable_files < <(get_stable_files)

        for f in "${stable_files[@]}"; do
            grep -qxF "$f" "$PROCESSED_LIST" && continue
            log "Processing: $(basename "$f")"
            bash "$SCRIPT_DIR/process_run.sh" "$f"
            echo "$f" >> "$PROCESSED_LIST"
        done

        n_stable="${#stable_files[@]}"
        log "PROCESSING: $n_stable / $TOTAL_FILES_EXPECTED stable files."

        # Manual trigger from crossrun.sh always proceeds to FINAL,
        # even if SKIP_FINAL_QUANT is set.
        if [[ -f "$TRIGGER_FILE" ]]; then
            log "Manual trigger detected (crossrun.sh). Proceeding to final quantitation."
            rm -f "$TRIGGER_FILE"
            set_phase "FINAL"
            continue
        fi

        if [[ $n_stable -ge $TOTAL_FILES_EXPECTED ]]; then
            if [[ "$SKIP_FINAL_QUANT" == "true" ]]; then
                log "All files processed. SKIP_FINAL_QUANT=true — skipping final step."
                set_phase "DONE"
            else
                set_phase "FINAL"
            fi
            continue
        fi
        ;;

    # -----------------------------------------------------------------------
    FINAL)
        FINAL_FILE_LIST="$STATE_DIR/final_files.txt"
        cp "$PROCESSED_LIST" "$FINAL_FILE_LIST"
        n_final=$(wc -l < "$FINAL_FILE_LIST")
        log "Running final MBR + quantitation ($n_final files)..."
        bash "$SCRIPT_DIR/final_quant.sh" "$FINAL_FILE_LIST"
        set_phase "DONE"
        continue
        ;;

    # -----------------------------------------------------------------------
    DONE)
        log "Pipeline complete. Results in $OUT_DIR/final/"
        exit 0
        ;;

    *)
        log "ERROR: unknown phase '$phase'" >&2
        exit 1
        ;;
    esac

    sleep "$POLL_INTERVAL"
done
