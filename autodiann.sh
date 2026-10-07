#!/bin/bash
# autodiann.sh — automated DIA-NN pipeline for streaming MS acquisitions
#
# Run directly (not via sbatch). Reads CPUS / MEM_PER_CPU / TIME_LIMIT from
# autodiann.conf and re-submits itself as a Slurm job with those resources.
# All pipeline steps run sequentially within that single allocation.
#
# Workflow:
#   1. (Optional) Generate in silico predicted library from FASTA
#   2. WAITING_FOR_PARAMS: once PARAM_OPT_MIN_FILES stable files present, run a
#      bulk search with --unrelated-runs on only the largest PARAM_OPT_MIN_FILES
#      of those stable files (never more, even if the full dataset has already
#      landed) to determine optimal scan window and mass accuracy; no .quant
#      files saved. Skip if both params set in config.
#   3. WAITING_FOR_EMP: pre-process each stable file with the in silico library
#      (fixed params), writing .quant files to a shared temp dir.
#      Once EMP_LIB_MIN_FILES stable files present, generate empirical library
#      using the largest EMP_LIB_MIN_FILES files; --use-quant reuses quants.
#   4. PROCESSING: reprocess every file with LIB_FOR_RUNS (empirical or in silico)
#      using fixed params. Fresh .quant files, no MBR.
#   5. FINAL: when TOTAL_FILES_EXPECTED files reached (or crossrun.sh triggered),
#      run quantitation matrices across all processed files. Match-between-runs
#      (MBR) is applied only if USE_MBR="true", or USE_MBR is blank and
#      USE_EMPIRICAL_FOR_RUNS="false".
#
# Multi-channel labelled samples (SILAC / plexDIA): set MULTIPLEX=true in the
# config; every DIA-NN search step then adds the channel flags built by
# multiplex_args.sh. The in silico library stays label-free.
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
OUT_DIR=$(expand "$OUT_DIR")

# RAW_DIR may name one directory or several, whitespace-separated (same
# convention as EXTRA_FASTAS). Each entry is ~-expanded independently, so
# directory paths must not themselves contain whitespace.
RAW_DIRS=()
for _d in ${RAW_DIR:-}; do
    _d=$(expand "$_d")
    # Absolute paths only: raw file paths end up in state files and, for
    # duplicate basenames, in the staging map read from another directory.
    [[ "$_d" == /* ]] || _d="${SLURM_SUBMIT_DIR:-$PWD}/$_d"
    RAW_DIRS+=("$_d")
done
if [[ ${#RAW_DIRS[@]} -eq 0 ]]; then
    echo "ERROR: RAW_DIR is not set in $CONF" >&2
    exit 1
fi
# Canonical space-joined form for logging and the env file.
RAW_DIR="${RAW_DIRS[*]}"

EXTRA_FASTAS_EXP=""
for _f in ${EXTRA_FASTAS:-}; do
    EXTRA_FASTAS_EXP="$EXTRA_FASTAS_EXP $(expand "$_f")"
done
EXTRA_FASTAS="${EXTRA_FASTAS_EXP# }"

SMTP_PASSWORD_FILE=$(expand "${SMTP_PASSWORD_FILE:-}")

# ---------------------------------------------------------------------------
# Multiplexing (SILAC / plexDIA)
# ---------------------------------------------------------------------------
# Validated here, before self-submission, so a config mistake fails at the
# command line rather than inside the Slurm job.

MULTIPLEX="${MULTIPLEX:-false}"
MULTIPLEX_LABEL="${MULTIPLEX_LABEL:-SILAC}"
MULTIPLEX_SITES="${MULTIPLEX_SITES:-KR}"
MULTIPLEX_CHANNELS="${MULTIPLEX_CHANNELS:-}"
MULTIPLEX_NORM="${MULTIPLEX_NORM:-channel-run-norm}"
MULTIPLEX_DECOY_CHANNEL="${MULTIPLEX_DECOY_CHANNEL:-}"
MULTIPLEX_EXTRA_FLAGS="${MULTIPLEX_EXTRA_FLAGS:-}"
MULTIPLEX_CHANNELS_SPEC=""

# Turn MULTIPLEX_CHANNELS ("L:0:0 M:4.025107:6.020129 ...") into the DIA-NN
# --channels value ("SILAC,L,KR,0:0; SILAC,M,KR,4.025107:6.020129; ...").
# Each channel needs one mass shift per residue in MULTIPLEX_SITES, in order.
build_multiplex_spec() {
    local err="ERROR: invalid multiplexing config in $CONF:"
    local entry name masses m n_sites
    local -a fields=() names=() parts=()

    MULTIPLEX_NORM="${MULTIPLEX_NORM#--}"
    case "$MULTIPLEX_NORM" in
        channel-run-norm|channel-spec-norm) ;;
        *) echo "$err MULTIPLEX_NORM must be channel-run-norm or channel-spec-norm (got '$MULTIPLEX_NORM')" >&2
           return 1 ;;
    esac
    if [[ ! "$MULTIPLEX_LABEL" =~ ^[A-Za-z0-9_-]+$ ]]; then
        echo "$err MULTIPLEX_LABEL must be letters, digits, '_' or '-' (got '$MULTIPLEX_LABEL')" >&2
        return 1
    fi
    if [[ ! "$MULTIPLEX_SITES" =~ ^[A-Za-z]+$ ]]; then
        echo "$err MULTIPLEX_SITES must be residue letters, e.g. KR (got '$MULTIPLEX_SITES')" >&2
        return 1
    fi
    n_sites=${#MULTIPLEX_SITES}

    for entry in $MULTIPLEX_CHANNELS; do
        IFS=: read -ra fields <<<"$entry"
        name="${fields[0]}"
        if [[ ! "$name" =~ ^[A-Za-z0-9_-]+$ ]]; then
            echo "$err channel '$entry': name must be letters, digits, '_' or '-'" >&2
            return 1
        fi
        if [[ $(( ${#fields[@]} - 1 )) -ne $n_sites ]]; then
            echo "$err channel '$entry': expected $n_sites mass shift(s) (one per residue in" \
                 "MULTIPLEX_SITES=$MULTIPLEX_SITES), got $(( ${#fields[@]} - 1 ))" >&2
            return 1
        fi
        for m in "${fields[@]:1}"; do
            if [[ ! "$m" =~ ^-?[0-9]+(\.[0-9]+)?$ ]]; then
                echo "$err channel '$entry': mass shift '$m' is not a number" >&2
                return 1
            fi
        done
        if [[ " ${names[*]-} " == *" $name "* ]]; then
            echo "$err channel name '$name' is used more than once" >&2
            return 1
        fi
        names+=("$name")
        masses=$(IFS=:; echo "${fields[*]:1}")
        parts+=("$MULTIPLEX_LABEL,$name,$MULTIPLEX_SITES,$masses")
    done

    if [[ ${#names[@]} -lt 2 ]]; then
        echo "$err MULTIPLEX_CHANNELS must list at least two channels" >&2
        return 1
    fi
    MULTIPLEX_CHANNELS_SPEC=$(printf '%s; ' "${parts[@]}")
    MULTIPLEX_CHANNELS_SPEC="${MULTIPLEX_CHANNELS_SPEC%; }"
}

if [[ "$MULTIPLEX" == "true" ]]; then
    build_multiplex_spec || exit 1
fi

# ---------------------------------------------------------------------------
# Self-submission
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

# Inside a Slurm job BASH_SOURCE[0] resolves to the spool copy; use the
# path captured at submission time instead.
SCRIPT_DIR="${AUTODIANN_SCRIPT_DIR:-$SCRIPT_DIR}"

# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------

GENERATE_INSILICO="${GENERATE_INSILICO:-false}"
USE_EMPIRICAL_FOR_RUNS="${USE_EMPIRICAL_FOR_RUNS:-false}"
USE_MBR="${USE_MBR:-}"
SKIP_FINAL_QUANT="${SKIP_FINAL_QUANT:-false}"
RERUN_FINAL_ONLY="${RERUN_FINAL_ONLY:-false}"
RERUN_FROM_SCRATCH="${RERUN_FROM_SCRATCH:-false}"
PARAM_OPT_MIN_FILES="${PARAM_OPT_MIN_FILES:-5}"
EMP_LIB_MIN_FILES="${EMP_LIB_MIN_FILES:-6}"
EMP_LIB_SUBSET_ONLY="${EMP_LIB_SUBSET_ONLY:-false}"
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
MS1_ERROR="${MS1_ERROR:-}"
CONT_QUANT_EXCLUDE="${CONT_QUANT_EXCLUDE:-}"
WHITELIST="${WHITELIST:-}"
BLACKLIST="${BLACKLIST:-}"
FILE_STABLE_SECS="${FILE_STABLE_SECS:-120}"
SLURM_PARTITION="${SLURM_PARTITION:-research}"
LIB_FOR_RUNS=""   # set after empirical library generation

THREADS="${THREADS_OVERRIDE:-$((SLURM_CPUS_PER_TASK * 2))}"

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
# Defined before any step that logs (e.g. the startup .quant cleanup below).

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

# ---------------------------------------------------------------------------
# State directory and files
# ---------------------------------------------------------------------------

STATE_DIR="$OUT_DIR/.autodiann_state"
mkdir -p "$STATE_DIR"

PREPROCESS_LIST="$STATE_DIR/preprocess_files.txt"
PROCESSED_LIST="$STATE_DIR/processed_files.txt"
SIZE_SNAPSHOT="$STATE_DIR/file_sizes.txt"
TRIGGER_FILE="$STATE_DIR/trigger_final"
STAGE_DIR="$STATE_DIR/staged"
STAGE_MAP="$STATE_DIR/staged_map.tsv"
touch "$PREPROCESS_LIST" "$PROCESSED_LIST" "$SIZE_SNAPSHOT"

STATE_FILE="$STATE_DIR/phase"

# ---------------------------------------------------------------------------
# Startup cleanup: remove empty .quant files left by interrupted batch runs.
# DIA-NN creates .quant files at the start of processing; if a job dies
# mid-batch these will be zero-byte and must not be reused via --use-quant.
# ---------------------------------------------------------------------------

for _qdir in "$OUT_DIR/temp" "$OUT_DIR/runs/temp"; do
    if [[ -d "$_qdir" ]]; then
        mapfile -t _empty_quants < <(find "$_qdir" -maxdepth 1 -name "*.quant" -empty)
        if [[ ${#_empty_quants[@]} -gt 0 ]]; then
            log "Removing ${#_empty_quants[@]} empty .quant file(s) from $_qdir"
            rm -f "${_empty_quants[@]}"
        fi
    fi
done

# ---------------------------------------------------------------------------
# Env file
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
RAW_DIR='$RAW_DIR'
OUT_DIR='$OUT_DIR'
LIB_FOR_RUNS='$LIB_FOR_RUNS'
USE_EMPIRICAL_FOR_RUNS='$USE_EMPIRICAL_FOR_RUNS'
USE_MBR='$USE_MBR'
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
ENZYME='$ENZYME'
VAR_MODS='$VAR_MODS'
MOD_FLAGS='$MOD_FLAGS'
SCAN_WINDOW='$SCAN_WINDOW'
MZ_ERROR='$MZ_ERROR'
MS1_ERROR='$MS1_ERROR'
THREADS='$THREADS'
MULTIPLEX='$MULTIPLEX'
MULTIPLEX_LABEL='$MULTIPLEX_LABEL'
MULTIPLEX_SITES='$MULTIPLEX_SITES'
MULTIPLEX_CHANNELS_SPEC='$MULTIPLEX_CHANNELS_SPEC'
MULTIPLEX_NORM='$MULTIPLEX_NORM'
MULTIPLEX_DECOY_CHANNEL='$MULTIPLEX_DECOY_CHANNEL'
MULTIPLEX_EXTRA_FLAGS='$MULTIPLEX_EXTRA_FLAGS'
NOTIFY_EMAIL='${NOTIFY_EMAIL:-}'
SMTP_HOST='${SMTP_HOST:-}'
SMTP_PORT='${SMTP_PORT:-587}'
SMTP_USER='${SMTP_USER:-}'
SMTP_PASSWORD='${SMTP_PASSWORD:-}'
SMTP_PASSWORD_FILE='$SMTP_PASSWORD_FILE'
SMTP_FROM='${SMTP_FROM:-}'
EOF
}

write_env_file

# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------

# Send a pipeline notification email. Checkpoint events (all except
# pipeline_done) are suppressed when VERBOSE_NOTIFICATIONS=false.
send_notify() {
    local event="$1"; shift
    if [[ "$event" != "pipeline_done" && "${VERBOSE_NOTIFICATIONS:-true}" != "true" ]]; then
        return 0
    fi
    if [[ -z "$ENV_FILE" ]]; then
        log "WARNING: ENV_FILE not set, skipping notification"
        return 1
    fi
    log "Sending notification: event=$event, env=$ENV_FILE, start=$PIPELINE_START"
    python3 "$SCRIPT_DIR/email_notify.py" \
        --env "$ENV_FILE" \
        --event "$event" \
        --start "$PIPELINE_START" \
        --thread-file "$STATE_DIR/email_thread_id" \
        "$@" \
        || log "WARNING: email notification failed (non-fatal)"
}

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

# Stand-in name for a raw file whose basename is not unique across RAW_DIRS.
# Prefixed with the containing directory's name; $2="hash" additionally mixes in
# a digest of the full path, for when that prefix is itself ambiguous.
staged_name() {
    local real="$1" mode="$2" base parent
    base="$(basename "$real")"
    parent="$(basename "$(dirname "$real")")"
    parent="${parent//[^A-Za-z0-9._-]/_}"
    if [[ "$mode" == "hash" ]]; then
        printf '%s-%s__%s\n' "$parent" \
            "$(printf '%s' "$real" | md5sum | cut -c1-8)" "$base"
    else
        printf '%s__%s\n' "$parent" "$base"
    fi
}

# Emit one path per valid raw file found across all RAW_DIRS.
#
# DIA-NN keys report run names (and, before 2.x, .quant files) on the basename
# alone, so files that share a basename across raw directories — or across
# subdirectories of one — would collide in the report and matrices. Such files
# are emitted as disambiguated paths under $STAGE_DIR instead of their real
# paths; those paths hold a copy of the raw file only while a DIA-NN step is
# using it (see stage_in / stage_out — symlinks are not an option, as DIA-NN's
# Thermo reader cannot open .raw files through them). Files with a unique basename are emitted unchanged, so single-directory runs (and
# existing state files) are unaffected.
get_valid_files() {
    local -a roots=() dupes=()
    local d f name flag scan ambiguous n_dupes=0

    for d in "${RAW_DIRS[@]}"; do
        [[ -d "$d" ]] && roots+=("$d")
    done
    [[ ${#roots[@]} -gt 0 ]] || return 0

    scan=$(mktemp "$STATE_DIR/.scan.XXXXXX")

    # Field 1 is the symlink-resolved path, used only to drop files reached
    # twice via overlapping or repeated RAW_DIRS entries; field 2 is the path
    # as found, which is what the pipeline uses.
    while IFS= read -r -d '' f; do
        file_is_valid "$f" || continue
        printf '%s\t%s\n' "$(readlink -f "$f" 2>/dev/null || echo "$f")" "$f"
    done < <(find "${roots[@]}" \
        \( -type d -name "*.d" -print0 -prune \) \
        -o \( -type f \( -name "*.raw" -o -name "*.mzML" -o -name "*.mzml" \) -print0 \) \
    | sort -z) | sort -u -t"$(printf '\t')" -k1,1 > "$scan"

    # Mark each file U (basename unique across all raw dirs) or D (duplicated).
    while IFS="$(printf '\t')" read -r flag f; do
        if [[ "$flag" == "U" ]]; then
            echo "$f"
        else
            dupes+=("$f")
        fi
    done < <(awk -F'\t' '
        NR==FNR { n=split($2,p,"/"); c[p[n]]++; next }
        { n=split($2,p,"/"); printf "%s\t%s\n", (c[p[n]]>1 ? "D" : "U"), $2 }
    ' "$scan" "$scan")

    n_dupes=${#dupes[@]}
    if [[ $n_dupes -eq 0 ]]; then
        rm -f "$scan"
        return 0
    fi

    # Assign each duplicate a staged name. The directory-name prefix is enough
    # in the common case; where it is not (identical directory names, or a
    # subdirectory layout that maps two files to the same prefix) every file in
    # that group falls back to the path-hash form, so the assignment depends
    # only on the file set and not on what is already in $STAGE_DIR.
    : > "$scan.names"
    for f in "${dupes[@]}"; do
        printf '%s\t%s\n' "$(staged_name "$f" plain)" "$f" >> "$scan.names"
    done
    ambiguous=$(awk -F'\t' '{c[$1]++} END {for (n in c) if (c[n]>1) print n}' "$scan.names")

    # Only the name and mapping are assigned here; the copy itself is made by
    # stage_in just before a DIA-NN step that needs it.
    : > "$STAGE_MAP.tmp"
    while IFS="$(printf '\t')" read -r name f; do
        if [[ -n "$ambiguous" ]] && grep -qxF "$name" <<<"$ambiguous"; then
            name="$(staged_name "$f" hash)"
        fi
        printf '%s\t%s\n' "$STAGE_DIR/$name" "$f" >> "$STAGE_MAP.tmp"
        echo "$STAGE_DIR/$name"
    done < "$scan.names"

    # Report only when the duplicate set changes — this runs every poll, and
    # stdout is the file list, so the notice goes to stderr.
    if ! cmp -s "$STAGE_MAP.tmp" "$STAGE_MAP" 2>/dev/null; then
        echo "[$(date '+%Y-%m-%d %H:%M:%S')] $n_dupes raw file(s) share a basename" \
             "across RAW_DIR entries; processing them under disambiguated names in" \
             "$STAGE_DIR (mapping: $STAGE_MAP)" >&2
    fi
    mv "$STAGE_MAP.tmp" "$STAGE_MAP"
    rm -f "$scan" "$scan.names"
}

# Real raw file behind pipeline path $1: the source recorded in $STAGE_MAP for
# a staged path, otherwise $1 itself.
source_of() {
    local src=""
    if [[ "$1" == "$STAGE_DIR/"* && -f "$STAGE_MAP" ]]; then
        src=$(awk -F'\t' -v p="$1" '$1==p { print $2; exit }' "$STAGE_MAP")
    fi
    echo "${src:-$1}"
}

# Materialise the staged entries of file list $1 as copies of their sources.
# A copy whose size and mtime already match its source is kept. Copies go via
# a temp name so an interrupted copy never looks complete. If a copy cannot be
# made, halt: running without it would silently drop that run.
stage_in() {
    local f src tmp
    mkdir -p "$STAGE_DIR"
    while IFS= read -r f; do
        [[ "$f" == "$STAGE_DIR/"* ]] || continue
        src=$(source_of "$f")
        if [[ "$src" == "$f" ]]; then
            log "ERROR: staged file $f has no source in $STAGE_MAP." >&2
            exit 1
        fi
        if [[ -f "$f" && ! -L "$f" \
              && "$(stat -c '%s %Y' "$f")" == "$(stat -Lc '%s %Y' "$src" 2>/dev/null)" ]]; then
            continue
        fi
        rm -f "$f"
        tmp="$f.partial"
        # Keep the source's mtime so the copy is indistinguishable across steps.
        if ! cp --preserve=timestamps "$src" "$tmp" || ! mv -f "$tmp" "$f"; then
            rm -f "$tmp"
            log "ERROR: could not copy $src to $f (disk full or source unreadable?)." \
                "Free space under $STAGE_DIR, or rename the raw files so basenames are" \
                "unique across RAW_DIR, then restart." >&2
            exit 1
        fi
    done < "$1"
}

# Delete the staged copies named in file list $1 once a DIA-NN step is done.
stage_out() {
    local f
    while IFS= read -r f; do
        [[ "$f" == "$STAGE_DIR/"* ]] && rm -f "$f" "$f.partial"
    done < "$1"
    return 0
}

# Delete every staged copy (leftovers of an interrupted step, or links made by
# older versions). Keeps $STAGE_MAP, which lives outside $STAGE_DIR.
clear_staged_copies() {
    [[ -d "$STAGE_DIR" ]] && find "$STAGE_DIR" -mindepth 1 -maxdepth 1 \
        \( -type f -o -type l \) -delete
    return 0
}

get_stable_files() {
    local now f src size mtime age prev_size
    now=$(date +%s)
    local tmp
    tmp=$(mktemp "$STATE_DIR/.snapshot.XXXXXX")

    while IFS= read -r f; do
        # Staged entries are usually absent between steps; the size/mtime
        # that matter are the source raw file's.
        src=$(source_of "$f")
        size=$(stat -Lc %s "$src" 2>/dev/null) || continue
        [[ $size -gt 0 ]] || continue
        mtime=$(stat -Lc %Y "$src" 2>/dev/null) || continue
        age=$(( now - mtime ))

        printf '%s\t%s\n' "$f" "$size" >> "$tmp"

        prev_size=$(awk -F'\t' -v p="$f" '$1==p{print $2}' "$SIZE_SNAPSHOT")

        if [[ "$size" == "$prev_size" && $age -ge $FILE_STABLE_SECS ]]; then
            echo "$f"
        fi
    done < <(get_valid_files)

    mv "$tmp" "$SIZE_SNAPSHOT"
}

top_n_by_size() {
    local n="$1"; shift
    for f in "$@"; do
        size=$(stat -Lc %s "$(source_of "$f")" 2>/dev/null) || continue
        printf '%s\t%s\n' "$size" "$f"
    done | sort -rn | head -n "$n" | cut -f2
}

# ---------------------------------------------------------------------------
# Parameter inference
# ---------------------------------------------------------------------------

# Echo $1 if it is a positive number, else nothing. DIA-NN reports 0 (its
# "automatic" value) when it could not determine a setting.
positive_or_empty() {
    awk -v v="$1" 'BEGIN { if (v ~ /^[0-9]*\.?[0-9]+$/ && v + 0 > 0) print v }'
}

# Median of the positive values matching the grep -oP pattern $1 in log $2
# (lower middle for an even count, so the result is always an observed value).
per_run_median() {
    [[ -f "$2" ]] || return 0
    grep -oP "$1" "$2" 2>/dev/null | awk '$1 + 0 > 0' | sort -g \
        | awk '{ v[NR] = $1 } END { if (NR) print v[int((NR + 1) / 2)] }'
}

# Parse SCAN_WINDOW and MZ_ERROR from DIA-NN logs if not already set.
# Checks the parameter optimisation log's averaged line first; if that is
# missing or zero (DIA-NN averages in runs that failed to load, yielding 0),
# falls back to the median of the per-run values in the same log, then to the
# empirical library generation log.
infer_params_from_log() {
    local opt_log="$STATE_DIR/opt_params.log"
    local emp_log="$STATE_DIR/empirical.log"
    local sw="" me="" ms1=""

    if [[ -z "$SCAN_WINDOW" ]]; then
        # opt log: "Averaged recommended settings for this experiment: ... Scan window = N"
        [[ -f "$opt_log" ]] && sw=$(positive_or_empty "$(grep -oP 'Averaged recommended settings.*?[Ss]can.?window\s*=\s*\K[0-9]+' "$opt_log" 2>/dev/null | tail -1)")
        # per-run values in the opt log: "Scan window radius set to N"
        if [[ -z "$sw" ]]; then
            sw=$(per_run_median 'Scan window radius set to \K[0-9]+' "$opt_log")
            [[ -n "$sw" ]] && log "Opt log averaged scan window missing or 0; using per-run median."
        fi
        # empirical log fallback
        [[ -z "$sw" && -f "$emp_log" ]] && sw=$(positive_or_empty "$(grep -oP 'Scan window radius set to \K[0-9]+' "$emp_log" 2>/dev/null | tail -1)")
        if [[ -n "$sw" ]]; then
            SCAN_WINDOW="$sw"
            log "Set SCAN_WINDOW=$SCAN_WINDOW"
        fi
    fi

    if [[ -z "$MZ_ERROR" ]]; then
        # opt log: "... Mass accuracy = Nppm ..." (MS2)
        [[ -f "$opt_log" ]] && me=$(positive_or_empty "$(grep -oP 'Averaged recommended settings.*?[Mm]ass accuracy\s*=\s*\K[0-9.]+' "$opt_log" 2>/dev/null | tail -1)")
        # per-run values in the opt log: "Optimised mass accuracy: X ppm"
        if [[ -z "$me" ]]; then
            me=$(per_run_median 'Optimised mass accuracy: \K[0-9.]+' "$opt_log")
            [[ -n "$me" ]] && log "Opt log averaged mass accuracy missing or 0; using per-run median."
        fi
        [[ -z "$me" && -f "$emp_log" ]] && me=$(positive_or_empty "$(grep -oP 'Recommended MS2 mass accuracy: \K[0-9.]+' "$emp_log" 2>/dev/null | tail -1)")
        if [[ -n "$me" ]]; then
            MZ_ERROR="$me"
            log "Set MZ_ERROR=$MZ_ERROR"
        fi
    fi

    if [[ -z "$MS1_ERROR" ]]; then
        # opt log: "... MS1 accuracy = Nppm ..."
        [[ -f "$opt_log" ]] && ms1=$(positive_or_empty "$(grep -oP 'Averaged recommended settings.*?MS1 accuracy\s*=\s*\K[0-9.]+' "$opt_log" 2>/dev/null | tail -1)")
        # per-run values in the opt log: "Recommended MS1 mass accuracy setting: X ppm"
        if [[ -z "$ms1" ]]; then
            ms1=$(per_run_median 'Recommended MS1 mass accuracy setting: \K[0-9.]+' "$opt_log")
            [[ -n "$ms1" ]] && log "Opt log averaged MS1 accuracy missing or 0; using per-run median."
        fi
        if [[ -n "$ms1" ]]; then
            MS1_ERROR="$ms1"
            log "Set MS1_ERROR=$MS1_ERROR"
        fi
    fi
}

# Warn loudly when DIA-NN skipped raw files in log $1 (they contribute zeros to
# its "Averaged recommended settings" line and nothing to the report).
warn_failed_loads() {
    local lg="$1" n_failed
    [[ -f "$lg" ]] || return 0
    n_failed=$(grep -c 'ERROR: cannot load the file, skipping' "$lg" 2>/dev/null || true)
    if [[ ${n_failed:-0} -gt 0 ]]; then
        log "WARNING: DIA-NN failed to load $n_failed raw file(s); see $lg:"
        grep -B3 'ERROR: cannot load the file, skipping' "$lg" \
            | grep -oP 'Loading run \K.*' | while IFS= read -r f; do log "  $f"; done
    fi
}

# Path of the .quant file DIA-NN 2.x writes to temp dir $1 for raw file $2:
# the raw path exactly as passed to --f (symlinks not resolved), with '/' and
# '.' replaced by '_'.
quant_file_for() {
    local p="$2"
    p="${p//\//_}"
    p="${p//./_}"
    printf '%s/%s.quant\n' "$1" "$p"
}

# True if temp dir $1 holds a non-empty .quant for raw file $2, under either
# the DIA-NN 2.x full-path name or the older basename name.
has_quant() {
    [[ -s "$(quant_file_for "$1" "$2")" || -s "$1/$(basename "$2").quant" ]]
}

resolve_lib_for_runs() {
    if [[ "$USE_EMPIRICAL_FOR_RUNS" == "true" ]]; then
        LIB_FOR_RUNS="$OUT_DIR/library-empirical.parquet"
    else
        LIB_FOR_RUNS="$INSILICO_LIB_DIR/library-predict.predicted.speclib"
        log "USE_EMPIRICAL_FOR_RUNS=false: using in silico library for per-run and final steps"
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
log "RAW_DIR (${#RAW_DIRS[@]} dir(s)):"
for _d in "${RAW_DIRS[@]}"; do
    if [[ -d "$_d" ]]; then
        log "  $_d"
    else
        log "  $_d  [does not exist yet — will be picked up if created]"
    fi
done
log "OUT_DIR=$OUT_DIR  THREADS=$THREADS"
if [[ "$MULTIPLEX" == "true" ]]; then
    log "Multiplexing: $MULTIPLEX_LABEL on $MULTIPLEX_SITES, --$MULTIPLEX_NORM"
    log "  --channels $MULTIPLEX_CHANNELS_SPEC"
fi
mkdir -p "$OUT_DIR"

# Staged raw-file copies exist only for the duration of the DIA-NN step using
# them; drop any left by an interrupted step now, and on any exit.
clear_staged_copies
trap clear_staged_copies EXIT

# Recover params inferred during a previous run so that a restart doesn't
# overwrite SCAN_WINDOW / MZ_ERROR / MS1_ERROR / LIB_FOR_RUNS with the blank
# defaults from the config file. Safe no-op on the very first run.
infer_params_from_log
resolve_lib_for_runs
write_env_file

# ---- RERUN_FROM_SCRATCH override -------------------------------------------

if [[ "$RERUN_FROM_SCRATCH" == "true" ]]; then
    log "RERUN_FROM_SCRATCH=true: wiping intermediate outputs and restarting from step 1."

    # All .quant files in both temp dirs
    for _qdir in "$OUT_DIR/temp" "$OUT_DIR/runs/temp"; do
        if [[ -d "$_qdir" ]]; then
            find "$_qdir" -maxdepth 1 -name "*.quant" -delete
            log "Cleared .quant files from $_qdir"
        fi
    done

    # Empirical library and all DIA-NN output reports
    rm -f "$OUT_DIR/library-empirical.parquet" \
          "$OUT_DIR/report-empirical.parquet" \
          "$OUT_DIR/preprocess_report.parquet" \
          "$OUT_DIR/runs/report.parquet"

    # Parameter and empirical-library logs, file lists
    rm -f "$STATE_DIR/opt_params.log" "$STATE_DIR/opt_files.txt" \
          "$STATE_DIR/empirical.log"  "$STATE_DIR/emp_files.txt" \
          "$STATE_DIR/diann_env.sh"

    # Staged copies of duplicate raw filenames and their mapping — rebuilt on scan
    rm -rf "$STAGE_DIR"
    rm -f "$STAGE_MAP"

    # Tracking lists and phase — resets state machine to INIT
    > "$PREPROCESS_LIST"
    > "$PROCESSED_LIST"
    > "$SIZE_SNAPSHOT"
    rm -f "$STATE_FILE"

    # Re-infer or clear inferred params so config values take precedence
    SCAN_WINDOW="${SCAN_WINDOW:-}"
    MZ_ERROR="${MZ_ERROR:-}"
    MS1_ERROR="${MS1_ERROR:-}"

    log "Scratch reset complete."
fi

# ---- Revalidate PROCESSED_LIST against existing quant files ----------------
# Quant files deleted by the startup cleanup (empty after a crash) were not
# yet regenerated because the files were already in PROCESSED_LIST. Remove
# those entries so process_run.sh re-runs them. If the pipeline has already
# advanced to FINAL or DONE, reset to PROCESSING so re-processing happens
# before the final step.

if [[ "$RERUN_FINAL_ONLY" != "true" && -s "$PROCESSED_LIST" ]]; then
    _pruned=0
    _tmp_pl=$(mktemp "$STATE_DIR/.proclist.XXXXXX")
    while IFS= read -r f; do
        if has_quant "$OUT_DIR/runs/temp" "$f"; then
            echo "$f" >> "$_tmp_pl"
        else
            log "Quant missing for $(basename "$f") — will re-process."
            _pruned=1
        fi
    done < "$PROCESSED_LIST"
    if [[ $_pruned -eq 1 ]]; then
        mv "$_tmp_pl" "$PROCESSED_LIST"
        _cur=$(get_phase)
        if [[ "$_cur" == "FINAL" || "$_cur" == "DONE" ]]; then
            set_phase "PROCESSING"
        fi
    else
        rm -f "$_tmp_pl"
    fi
fi

# ---- RERUN_FINAL_ONLY override ---------------------------------------------

if [[ "$RERUN_FINAL_ONLY" == "true" ]]; then
    log "RERUN_FINAL_ONLY=true: jumping directly to final MBR + quantitation."
    infer_params_from_log
    resolve_lib_for_runs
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

    # Skip parameter optimisation if both values are already set in config.
    if [[ -n "$SCAN_WINDOW" && -n "$MZ_ERROR" ]]; then
        log "SCAN_WINDOW and MZ_ERROR already set in config; skipping parameter optimisation."
        write_env_file
        set_phase "WAITING_FOR_EMP"
    else
        set_phase "WAITING_FOR_PARAMS"
    fi
fi

# ---- Main polling loop -----------------------------------------------------

PIPELINE_START=$(date '+%Y-%m-%dT%H:%M:%S')

while true; do
    phase=$(get_phase)

    case "$phase" in

    # -----------------------------------------------------------------------
    WAITING_FOR_PARAMS)
        # Check whether a previous (possibly interrupted) opt run already
        # produced usable parameters before waiting for more files.
        infer_params_from_log
        if [[ -n "$SCAN_WINDOW" && -n "$MZ_ERROR" ]]; then
            log "Parameters available (SCAN_WINDOW=$SCAN_WINDOW, MZ_ERROR=$MZ_ERROR). Proceeding."
            write_env_file
            set_phase "WAITING_FOR_EMP"
            continue
        fi

        mapfile -t stable_files < <(get_stable_files)
        n_stable="${#stable_files[@]}"
        log "WAITING_FOR_PARAMS: $n_stable / $PARAM_OPT_MIN_FILES stable files present."

        if [[ $n_stable -ge $PARAM_OPT_MIN_FILES ]]; then
            OPT_FILE_LIST="$STATE_DIR/opt_files.txt"
            mapfile -t opt_files < <(top_n_by_size "$PARAM_OPT_MIN_FILES" "${stable_files[@]}")
            printf '%s\n' "${opt_files[@]}" > "$OPT_FILE_LIST"
            set_phase "OPT_RUNNING"
            log "Running parameter optimisation (${#opt_files[@]} files)..."
            stage_in "$OPT_FILE_LIST"
            bash "$SCRIPT_DIR/opt_params.sh" "$OPT_FILE_LIST" \
                2>&1 | tee "$STATE_DIR/opt_params.log"
            stage_out "$OPT_FILE_LIST"
            warn_failed_loads "$STATE_DIR/opt_params.log"
            infer_params_from_log
            if [[ -z "$SCAN_WINDOW" || -z "$MZ_ERROR" ]]; then
                log "WARNING: could not parse parameters from opt log." \
                    "Check $STATE_DIR/opt_params.log for 'Averaged recommended settings'." \
                    "Set SCAN_WINDOW and MZ_ERROR manually in config to proceed."
            fi
            write_env_file
            send_notify opt_done
            set_phase "WAITING_FOR_EMP"
            continue
        fi
        ;;

    # -----------------------------------------------------------------------
    OPT_RUNNING)
        # Restart recovery: opt run was interrupted. Re-run with saved file list.
        OPT_FILE_LIST="$STATE_DIR/opt_files.txt"
        if [[ ! -f "$OPT_FILE_LIST" ]]; then
            log "WARNING: OPT_RUNNING phase but opt_files.txt missing; resetting to WAITING_FOR_PARAMS."
            set_phase "WAITING_FOR_PARAMS"
            continue
        fi
        log "Restarting parameter optimisation..."
        stage_in "$OPT_FILE_LIST"
        bash "$SCRIPT_DIR/opt_params.sh" "$OPT_FILE_LIST" \
            2>&1 | tee "$STATE_DIR/opt_params.log"
        stage_out "$OPT_FILE_LIST"
        warn_failed_loads "$STATE_DIR/opt_params.log"
        infer_params_from_log
        if [[ -z "$SCAN_WINDOW" || -z "$MZ_ERROR" ]]; then
            log "WARNING: could not parse parameters from opt log." \
                "Set SCAN_WINDOW and MZ_ERROR manually in config to proceed."
        fi
        write_env_file
        send_notify opt_done
        set_phase "WAITING_FOR_EMP"
        continue
        ;;

    # -----------------------------------------------------------------------
    WAITING_FOR_EMP)
        mapfile -t stable_files < <(get_stable_files)

        # When EMP_LIB_SUBSET_ONLY is set, restrict pre-processing to the
        # EMP_LIB_MIN_FILES largest files so the empirical-lib phase mirrors
        # the parameter-optimisation step's file-count behaviour.
        if [[ "$EMP_LIB_SUBSET_ONLY" == "true" && ${#stable_files[@]} -gt $EMP_LIB_MIN_FILES ]]; then
            mapfile -t candidate_files < <(top_n_by_size "$EMP_LIB_MIN_FILES" "${stable_files[@]}")
        else
            candidate_files=("${stable_files[@]}")
        fi

        # Collect files not yet pre-processed and run them in one DIA-NN call
        # so the library is loaded only once.
        mapfile -t to_preprocess < <(
            for f in "${candidate_files[@]}"; do
                grep -qxF "$f" "$PREPROCESS_LIST" || echo "$f"
            done
        )
        if [[ ${#to_preprocess[@]} -gt 0 ]]; then
            PRE_BATCH="$STATE_DIR/preprocess_batch.txt"
            printf '%s\n' "${to_preprocess[@]}" > "$PRE_BATCH"
            log "Pre-processing (in silico): ${#to_preprocess[@]} file(s)."
            stage_in "$PRE_BATCH"
            bash "$SCRIPT_DIR/preprocess_run.sh" "$PRE_BATCH"
            stage_out "$PRE_BATCH"
            printf '%s\n' "${to_preprocess[@]}" >> "$PREPROCESS_LIST"
        fi

        n_stable="${#stable_files[@]}"
        log "WAITING_FOR_EMP: $n_stable / $EMP_LIB_MIN_FILES stable files present."

        if [[ $n_stable -ge $EMP_LIB_MIN_FILES ]]; then
            EMP_FILE_LIST="$STATE_DIR/emp_files.txt"
            if [[ ${#candidate_files[@]} -gt $EMP_LIB_MIN_FILES ]]; then
                log "Selecting top $EMP_LIB_MIN_FILES files by size from ${#candidate_files[@]} available."
                mapfile -t emp_files < <(top_n_by_size "$EMP_LIB_MIN_FILES" "${candidate_files[@]}")
            else
                emp_files=("${candidate_files[@]}")
            fi
            printf '%s\n' "${emp_files[@]}" > "$EMP_FILE_LIST"
            if [[ "$USE_EMPIRICAL_FOR_RUNS" != "true" ]]; then
                log "USE_EMPIRICAL_FOR_RUNS=false: skipping empirical library generation."
                resolve_lib_for_runs
                write_env_file
            else
                set_phase "EMP_RUNNING"
                log "Running empirical library generation (${#emp_files[@]} files, reusing .quant files)..."
                stage_in "$EMP_FILE_LIST"
                bash "$SCRIPT_DIR/gen_empirical.sh" "$EMP_FILE_LIST" \
                    2>&1 | tee "$STATE_DIR/empirical.log"
                stage_out "$EMP_FILE_LIST"
                infer_params_from_log
                resolve_lib_for_runs
                write_env_file
                send_notify emp_done
            fi
            set_phase "PROCESSING"
            continue
        fi
        ;;

    # -----------------------------------------------------------------------
    EMP_RUNNING)
        EMP_FILE_LIST="$STATE_DIR/emp_files.txt"
        if [[ ! -f "$EMP_FILE_LIST" ]]; then
            log "WARNING: EMP_RUNNING but emp_files.txt missing; resetting to WAITING_FOR_EMP."
            set_phase "WAITING_FOR_EMP"
            continue
        fi
        if [[ "$USE_EMPIRICAL_FOR_RUNS" != "true" ]]; then
            log "USE_EMPIRICAL_FOR_RUNS=false: skipping empirical library generation."
            resolve_lib_for_runs
            write_env_file
        else
            log "Restarting empirical library generation (reusing available .quant files)..."
            stage_in "$EMP_FILE_LIST"
            bash "$SCRIPT_DIR/gen_empirical.sh" "$EMP_FILE_LIST" \
                2>&1 | tee "$STATE_DIR/empirical.log"
            stage_out "$EMP_FILE_LIST"
            infer_params_from_log
            resolve_lib_for_runs
            write_env_file
            send_notify emp_done
        fi
        set_phase "PROCESSING"
        continue
        ;;

    # -----------------------------------------------------------------------
    PROCESSING)
        mapfile -t stable_files < <(get_stable_files)

        # Collect all stable files not yet processed and run them in one
        # DIA-NN call so the library is loaded only once.
        mapfile -t to_process < <(
            for f in "${stable_files[@]}"; do
                grep -qxF "$f" "$PROCESSED_LIST" || echo "$f"
            done
        )
        if [[ ${#to_process[@]} -gt 0 ]]; then
            PROC_BATCH="$STATE_DIR/process_batch.txt"
            printf '%s\n' "${to_process[@]}" > "$PROC_BATCH"
            log "Processing: ${#to_process[@]} file(s)."
            stage_in "$PROC_BATCH"
            bash "$SCRIPT_DIR/process_run.sh" "$PROC_BATCH"
            stage_out "$PROC_BATCH"
            printf '%s\n' "${to_process[@]}" >> "$PROCESSED_LIST"
        fi

        n_stable="${#stable_files[@]}"
        log "PROCESSING: $n_stable / $TOTAL_FILES_EXPECTED stable files."

        if [[ -f "$TRIGGER_FILE" ]]; then
            log "Manual trigger detected (crossrun.sh). Proceeding to final quantitation."
            rm -f "$TRIGGER_FILE"
            send_notify processing_done --n-files "$n_stable"
            set_phase "FINAL"
            continue
        fi

        if [[ $n_stable -ge $TOTAL_FILES_EXPECTED ]]; then
            if [[ "$SKIP_FINAL_QUANT" == "true" ]]; then
                log "All files processed. SKIP_FINAL_QUANT=true — skipping final step."
                set_phase "DONE"
            else
                send_notify processing_done --n-files "$n_stable"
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
        stage_in "$FINAL_FILE_LIST"
        bash "$SCRIPT_DIR/final_quant.sh" "$FINAL_FILE_LIST" "$ENV_FILE"
        stage_out "$FINAL_FILE_LIST"
        send_notify pipeline_done --n-files "$n_final"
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
