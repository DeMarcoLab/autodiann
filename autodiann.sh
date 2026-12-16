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
#   3. WAITING_FOR_EMP (only with USE_EMPIRICAL_FOR_RUNS="true"; skipped
#      otherwise): pre-process each stable file with the in silico library
#      (fixed params), writing .quant files to a shared temp dir.
#      Once EMP_LIB_MIN_FILES stable files present, generate empirical library
#      using the largest EMP_LIB_MIN_FILES files; --use-quant reuses quants.
#   4. PROCESSING: process every file with LIB_FOR_RUNS (empirical or in silico)
#      using fixed params. Fresh .quant files, no MBR.
#   5. FINAL: when TOTAL_FILES_EXPECTED files reached (or crossrun.sh triggered),
#      run quantitation matrices across all processed files. Match-between-runs
#      (MBR) is applied only if USE_MBR="true", or USE_MBR is blank and
#      USE_EMPIRICAL_FOR_RUNS="false".
#
# Multi-channel labelled samples (SILAC / plexDIA): set MULTIPLEX=true in the
# config; every DIA-NN search step then adds the channel flags built by
# diann_cfg.sh. The in silico library stays label-free.
#
# Usage (from the directory containing autodiann.conf):
#   bash autodiann/autodiann.sh
#   bash autodiann/autodiann.sh /path/to/autodiann.conf
#   bash autodiann/autodiann.sh --validate [--json] [/path/to/autodiann.conf]
#
# --validate checks the config, paths and Slurm access without submitting
# anything; exit status 0 = no errors, 1 = errors. --json prints the result as
# JSON (for tools such as a UI).
#
# While running, the job keeps a machine-readable summary of its progress in
# OUT_DIR/.autodiann_state/status.json (see "Status file" in README.md).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

VALIDATE=false
VALIDATE_JSON=false
while [[ $# -gt 0 ]]; do
    case "$1" in
        --validate) VALIDATE=true ;;
        --json)     VALIDATE_JSON=true ;;
        --)         shift; break ;;
        -*)         echo "ERROR: unknown option: $1" >&2
                    echo "Usage: $(basename "$0") [--validate [--json]] [autodiann.conf]" >&2
                    exit 2 ;;
        *)          break ;;
    esac
    shift
done
CONF="${1:-${SLURM_SUBMIT_DIR:-$PWD}/autodiann.conf}"

# ---------------------------------------------------------------------------
# JSON output and config validation helpers
# ---------------------------------------------------------------------------

# Print $1 as a JSON string.
json_str() {
    local s="$1"
    s="${s//\\/\\\\}"
    s="${s//\"/\\\"}"
    s="${s//$'\n'/\\n}"
    s="${s//$'\r'/\\r}"
    s="${s//$'\t'/\\t}"
    printf '"%s"' "$s"
}

# Print $1 as a JSON number, or null if it is not a whole number.
json_int() {
    if [[ "$1" =~ ^[0-9]+$ ]]; then printf '%s' "$1"; else printf 'null'; fi
}

# Findings of --validate, each "KEY<TAB>message" (info: "name<TAB>value").
VALIDATE_ERRORS=()
VALIDATE_WARNINGS=()
VALIDATE_INFO=()

# A config problem: fatal normally, collected under --validate.
conf_error() {
    if [[ "$VALIDATE" == "true" ]]; then
        VALIDATE_ERRORS+=("$1"$'\t'"$2")
    else
        echo "ERROR: $2" >&2
        exit 1
    fi
}
conf_warning() { VALIDATE_WARNINGS+=("$1"$'\t'"$2"); }
conf_info()    { VALIDATE_INFO+=("$1"$'\t'"$2"); }

# Print the --validate result (text or JSON); exit 1 if there were errors.
validate_report() {
    local entry first n_err=${#VALIDATE_ERRORS[@]}
    if [[ "$VALIDATE_JSON" == "true" ]]; then
        _json_list() {
            local e first=1
            printf '['
            for e in "$@"; do
                [[ $first -eq 1 ]] || printf ','
                first=0
                printf '\n    {"key": %s, "message": %s}' \
                    "$(json_str "${e%%$'\t'*}")" "$(json_str "${e#*$'\t'}")"
            done
            [[ $first -eq 1 ]] && printf ']' || printf '\n  ]'
        }
        printf '{\n  "ok": %s,\n  "conf": %s,\n' \
            "$([[ $n_err -eq 0 ]] && echo true || echo false)" "$(json_str "$CONF")"
        printf '  "errors": %s,\n' "$(_json_list ${VALIDATE_ERRORS[@]+"${VALIDATE_ERRORS[@]}"})"
        printf '  "warnings": %s,\n' "$(_json_list ${VALIDATE_WARNINGS[@]+"${VALIDATE_WARNINGS[@]}"})"
        printf '  "info": {'
        first=1
        for entry in ${VALIDATE_INFO[@]+"${VALIDATE_INFO[@]}"}; do
            [[ $first -eq 1 ]] || printf ','
            first=0
            printf '\n    %s: %s' "$(json_str "${entry%%$'\t'*}")" "$(json_str "${entry#*$'\t'}")"
        done
        [[ $first -eq 1 ]] && printf '}\n}\n' || printf '\n  }\n}\n'
    else
        for entry in ${VALIDATE_ERRORS[@]+"${VALIDATE_ERRORS[@]}"}; do
            echo "ERROR   [${entry%%$'\t'*}] ${entry#*$'\t'}"
        done
        for entry in ${VALIDATE_WARNINGS[@]+"${VALIDATE_WARNINGS[@]}"}; do
            echo "WARNING [${entry%%$'\t'*}] ${entry#*$'\t'}"
        done
        for entry in ${VALIDATE_INFO[@]+"${VALIDATE_INFO[@]}"}; do
            echo "INFO    ${entry%%$'\t'*}: ${entry#*$'\t'}"
        done
        if [[ $n_err -eq 0 ]]; then
            echo "Config OK: $CONF"
        else
            echo "$n_err error(s) in $CONF"
        fi
    fi
    [[ $n_err -eq 0 ]]
}

if [[ ! -f "$CONF" ]]; then
    if [[ "$VALIDATE" == "true" ]]; then
        conf_error CONF "config file not found: $CONF"
        validate_report || exit 1
    fi
    echo "ERROR: config file not found: $CONF" >&2
    exit 1
fi

# shellcheck source=/dev/null
source "$CONF"

# Instrument settings are needed by --validate as well as the job.
INSTRUMENT="${INSTRUMENT:-auto}"
SYNCHRO_PASEF="${SYNCHRO_PASEF:-false}"

# USE_INSILICO_FOR_RUNS (older configs) is the inverse of USE_EMPIRICAL_FOR_RUNS,
# which wins when both are set.
if [[ -z "${USE_EMPIRICAL_FOR_RUNS:-}" && -n "${USE_INSILICO_FOR_RUNS:-}" ]]; then
    if [[ "$USE_INSILICO_FOR_RUNS" == "true" ]]; then
        USE_EMPIRICAL_FOR_RUNS=false
    else
        USE_EMPIRICAL_FOR_RUNS=true
    fi
fi

# ---------------------------------------------------------------------------
# Resolve ~ in paths
# ---------------------------------------------------------------------------
expand() { eval echo "$1"; }

INSILICO_LIB_DIR=$(expand "$INSILICO_LIB_DIR")
OUT_DIR=$(expand "$OUT_DIR")

# RAW_DIR may name one directory or several, whitespace-separated (same
# convention as FASTA and EXTRA_FASTAS). Each entry is ~-expanded independently, so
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
    conf_error RAW_DIR "RAW_DIR is not set in $CONF"
fi
# Canonical space-joined form for logging and the env file.
RAW_DIR="${RAW_DIRS[*]}"

# FASTA and EXTRA_FASTAS: whitespace-separated, each ~-expanded.
FASTA_EXP=""
for _f in ${FASTA:-}; do
    FASTA_EXP="$FASTA_EXP $(expand "$_f")"
done
FASTA="${FASTA_EXP# }"

EXTRA_FASTAS_EXP=""
for _f in ${EXTRA_FASTAS:-}; do
    EXTRA_FASTAS_EXP="$EXTRA_FASTAS_EXP $(expand "$_f")"
done
EXTRA_FASTAS="${EXTRA_FASTAS_EXP# }"

SMTP_PASSWORD_FILE=$(expand "${SMTP_PASSWORD_FILE:-}")

QC_STD_FASTA_EXP=""
for _f in ${QC_STD_FASTA:-}; do
    QC_STD_FASTA_EXP="$QC_STD_FASTA_EXP $(expand "$_f")"
done
QC_STD_FASTA="${QC_STD_FASTA_EXP# }"
QC_STD_LIBRARY=$(expand "${QC_STD_LIBRARY:-}")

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
    if [[ "$VALIDATE" == "true" ]]; then
        _mx_err=$(build_multiplex_spec 2>&1) \
            || conf_error MULTIPLEX_CHANNELS "${_mx_err#ERROR: }"
    else
        build_multiplex_spec || exit 1
    fi
fi

# ---------------------------------------------------------------------------
# Status file
# ---------------------------------------------------------------------------
# OUT_DIR/.autodiann_state/status.json is a machine-readable summary of the
# run for tools that monitor it. It is replaced atomically on submission,
# every phase change, every DIA-NN step and every poll, and once more when the
# job exits. Failing to write it never stops the pipeline.

STATE_DIR="$OUT_DIR/.autodiann_state"
STATUS_FILE="$STATE_DIR/status.json"
# Instrument family of the analysis ("bruker" or "raw-mzml"), fixed by the
# first raw file seen when INSTRUMENT=auto (see analysis_family).
INSTRUMENT_FILE="$STATE_DIR/instrument"
STATUS_JOB_ID="${SLURM_JOB_ID:-}"
STATUS_STARTED=""   # when the Slurm job started
STATUS_STEP=""      # what the pipeline is doing right now
STATUS_WARNING=""   # last WARNING logged
STATUS_ERROR=""     # last ERROR logged, or why the job stopped
n_stable=""         # stable raw files at the last scan
# Written by the interim report's own job (interim_quant.sh), and by
# submit_interim when it queues one.
INTERIM_STATUS="$STATE_DIR/interim_status.json"

now_iso() { date '+%Y-%m-%dT%H:%M:%S%z'; }

# Slurm job ID of the latest interim report job, if any.
interim_job_id() {
    grep -oP '"job_id": *"\K[0-9]+' "$INTERIM_STATUS" 2>/dev/null || true
}

# True unless Slurm job $1 has left the queue. When squeue itself fails the
# job is assumed to be still there, so a hiccup never queues a second one.
job_in_queue() {
    local q
    q=$(squeue -h -u "${USER:-$(whoami)}" -o %i 2>/dev/null) || return 0
    grep -qxF "$1" <<<"$q"
}

# State of the interim report: idle (none yet, or the last one succeeded),
# queued, running or failed. A job recorded as queued or running that is no
# longer in the queue was killed (scancel, time limit, node failure): failed.
interim_state() {
    local s j
    s=$(grep -oP '"state": *"\K[a-z]+' "$INTERIM_STATUS" 2>/dev/null || true)
    case "$s" in
        queued|running)
            j=$(interim_job_id)
            if [[ -z "$j" ]] || ! job_in_queue "$j"; then s=failed; fi ;;
        "") s=idle ;;
    esac
    echo "$s"
}

# Number of lines in file $1; nothing if it does not exist.
count_lines() {
    [[ -f "$1" ]] && echo $(( $(wc -l < "$1") ))
    return 0
}

# write_status <state> [exit code]. state: queued, running, done, failed or
# terminated (killed by a signal: scancel or the Slurm time limit).
write_status() {
    local state="$1" exit_code="${2:-}" tmp="$STATUS_FILE.tmp.$$"
    [[ -d "$STATE_DIR" ]] || return 0
    {
        cat > "$tmp" <<EOF
{
  "schema_version": 1,
  "state": $(json_str "$state"),
  "phase": $(json_str "$(cat "$STATE_DIR/phase" 2>/dev/null || echo INIT)"),
  "step": $(json_str "$STATUS_STEP"),
  "job_id": $(json_str "$STATUS_JOB_ID"),
  "conf": $(json_str "$CONF"),
  "use_empirical": $([[ "${USE_EMPIRICAL_FOR_RUNS:-false}" == "true" ]] && echo true || echo false),
  "out_dir": $(json_str "$OUT_DIR"),
  "instrument": $(json_str "$(cat "$INSTRUMENT_FILE" 2>/dev/null)"),
  "log": $(json_str "${STATUS_JOB_ID:+$OUT_DIR/autodiann_$STATUS_JOB_ID.log}"),
  "started_at": $(json_str "$STATUS_STARTED"),
  "updated_at": $(json_str "$(now_iso)"),
  "files": {
    "stable": $(json_int "$n_stable"),
    "preprocessed": $(json_int "$(count_lines "$STATE_DIR/preprocess_files.txt")"),
    "processed": $(json_int "$(count_lines "$STATE_DIR/processed_files.txt")"),
    "param_opt_min": $(json_int "${PARAM_OPT_MIN_FILES:-}"),
    "emp_lib_min": $(json_int "${EMP_LIB_MIN_FILES:-}"),
    "expected": $(json_int "${TOTAL_FILES_EXPECTED:-}")
  },
  "interim": {
    "enabled": $([[ "${INTERIM_UPDATES:-true}" == "true" ]] && echo true || echo false),
    "state": $(json_str "$(interim_state)"),
    "job_id": $(json_str "$(interim_job_id)"),
    "files": $(json_int "$(cat "$STATE_DIR/interim_n" 2>/dev/null)"),
    "updated_at": $(json_str "$(cat "$STATE_DIR/interim_updated_at" 2>/dev/null)"),
    "report": $(json_str "$([[ -f "$OUT_DIR/interim/report.parquet" ]] && echo "$OUT_DIR/interim/report.parquet")")
  },
  "params": {
    "scan_window": $(json_str "${SCAN_WINDOW:-}"),
    "mz_error": $(json_str "${MZ_ERROR:-}"),
    "ms1_error": $(json_str "${MS1_ERROR:-}")
  },
  "qc": $(cat "$OUT_DIR/qc/status.json" 2>/dev/null || echo null),
  "last_warning": $(json_str "$STATUS_WARNING"),
  "error": $(json_str "$STATUS_ERROR"),
  "exit_code": $(json_int "$exit_code")
}
EOF
        mv -f "$tmp" "$STATUS_FILE"
    } 2>/dev/null || rm -f "$tmp" 2>/dev/null
    return 0
}

# Record what the pipeline is about to do (shown as "step" in status.json).
set_step() { STATUS_STEP="$1"; write_status running; }

# ---------------------------------------------------------------------------
# --validate
# ---------------------------------------------------------------------------

# Kind of raw data at path $1: thermo (a .raw file), bruker (a timsTOF .d
# folder, which holds analysis.tdf), mzml, or unsupported (a .d folder from
# another vendor, e.g. Agilent, which DIA-NN on Linux cannot read). Prints
# nothing if $1 is not raw data. Extensions are matched in any case.
raw_kind() {
    # Patterns rather than ${b,,}: --validate also runs under Bash 3 (macOS).
    case "${1##*/}" in
        *.[dD])
            if [[ -f "$1/analysis.tdf" ]]; then echo bruker
            elif [[ -d "$1" ]]; then echo unsupported; fi ;;
        *.[rR][aA][wW])         [[ -f "$1" ]] && echo thermo ;;
        *.[mM][zZ][mM][lL])     [[ -f "$1" ]] && echo mzml ;;
    esac
    return 0
}

# Instrument family of raw-data kind $1: bruker, or raw-mzml (.raw and .mzML,
# which may be mixed). One analysis takes one family: DIA-NN advises against
# mixing timsTOF with other data, e.g. in one empirical library.
family_of() {
    if [[ "$1" == bruker ]]; then echo bruker; else echo raw-mzml; fi
}

# True if basename $1 passes WHITELIST/BLACKLIST.
passes_lists() {
    local name="$1" pat
    if [[ -n "${WHITELIST:-}" ]]; then
        for pat in $WHITELIST; do
            [[ "$name" == *"$pat"* ]] && return 0
        done
        return 1
    fi

    if [[ -n "${BLACKLIST:-}" ]]; then
        for pat in $BLACKLIST; do
            [[ "$name" == *"$pat"* ]] && return 1
        done
    fi

    return 0
}

# True if raw file $1 is supported raw data and passes WHITELIST/BLACKLIST.
file_is_valid() {
    case "$(raw_kind "$1")" in
        thermo|bruker|mzml) passes_lists "$(basename "$1")" ;;
        *) return 1 ;;
    esac
}

# Candidate raw data under directories $@, NUL-separated: .d folders (not
# descended into), and .raw / .mzML files, in any case. A Waters .raw is a
# folder and is not listed. The state directory of any autodiann analysis is
# skipped: with OUT_DIR inside RAW_DIR, its staged copies of raw files would
# otherwise be found as raw files themselves.
find_raw() {
    find "$@" \( -type d -name .autodiann_state -prune \) \
        -o \( -type d -iname "*.d" -print0 -prune \) \
        -o \( -type f \( -iname "*.raw" -o -iname "*.mzml" \) -print0 \)
}

# Deepest existing directory on the path to $1.
nearest_dir() {
    local d="$1"
    while [[ ! -d "$d" ]]; do d=$(dirname "$d"); done
    echo "$d"
}

# --validate checks on the raw data in directories $@: how many files each
# kind, whether they can share one analysis, and settings each kind needs.
validate_raw_data() {
    local kind f n_thermo=0 n_bruker=0 n_mzml=0 n_bad=0 n lib settings lib_charge
    local listed qc_out n_std=0 n_blank=0 n_qc_out=0
    listed=$(mktemp)
    # Each file once even if reached through overlapping RAW_DIR entries;
    # WHITELIST/BLACKLIST applied.
    while IFS=$'\t' read -r kind f; do
        case "$kind" in
            thermo) n_thermo=$(( n_thermo + 1 )) ;;
            bruker) n_bruker=$(( n_bruker + 1 )) ;;
            mzml) n_mzml=$(( n_mzml + 1 )) ;;
            unsupported) n_bad=$(( n_bad + 1 )) ;;
        esac
        case "$INSTRUMENT:$kind" in
            bruker:bruker|thermo:thermo|thermo:mzml|mzml:thermo|mzml:mzml) echo "$f" >> "$listed" ;;
            bruker:*|thermo:*|mzml:*) ;;
            *:thermo|*:bruker|*:mzml) echo "$f" >> "$listed" ;;
        esac
    done < <( { find_raw "$@" 2>/dev/null || true; } \
              | while IFS= read -r -d '' f; do
                    kind=$(raw_kind "$f")
                    if [[ -n "$kind" ]] && passes_lists "$(basename "$f")"; then
                        printf '%s\t%s\n' "$kind" "$(readlink -f "$f")"
                    fi
                done | sort -u)

    case "$INSTRUMENT" in
        bruker) n=$n_bruker ;;
        thermo|mzml) n=$(( n_thermo + n_mzml )) ;;
        *) n=$(( n_thermo + n_bruker + n_mzml )) ;;
    esac
    # QC runs (blanks, standards) are not counted toward TOTAL_FILES_EXPECTED
    # unless they join the samples' analysis (QC_IN_FINAL=true, and standards
    # without a library of their own), as in analysis_filter.
    if [[ -n "${QC_STANDARDS:-}${QC_BLANKS:-}" ]] && command -v python3 >/dev/null 2>&1 \
       && qc_out=$(python3 "$SCRIPT_DIR/qc_runs.py" classify --conf "$CONF" < "$listed" 2>/dev/null); then
        n_std=$(awk -F'\t' '$1 == "standard"' <<<"$qc_out" | wc -l | tr -d ' ')
        n_blank=$(awk -F'\t' '$1 == "blank"' <<<"$qc_out" | wc -l | tr -d ' ')
        if [[ "${QC_IN_FINAL:-false}" == "true" ]]; then
            [[ -n "${QC_STD_LIBRARY:-}${QC_STD_FASTA:-}" ]] && n_qc_out=$n_std
        else
            n_qc_out=$(( n_std + n_blank ))
        fi
        conf_info qc_runs_found "standards: $n_std, blanks: $n_blank ($n_qc_out not counted in TOTAL_FILES_EXPECTED)"
        n=$(( n - n_qc_out ))
    fi
    rm -f "$listed"
    conf_info raw_files_found "$n"
    conf_info instruments "thermo .raw: $n_thermo, bruker .d: $n_bruker, mzML: $n_mzml"

    if [[ $n_bad -gt 0 ]]; then
        conf_warning RAW_DIR "$n_bad .d folder(s) are not Bruker timsTOF data (no analysis.tdf; e.g. Agilent) and are ignored: convert them to .mzML"
    fi
    if [[ $n_bruker -gt 0 && $(( n_thermo + n_mzml )) -gt 0 ]]; then
        case "$INSTRUMENT" in
            bruker) conf_warning INSTRUMENT "INSTRUMENT=bruker: $(( n_thermo + n_mzml )) .raw/.mzML file(s) in RAW_DIR are ignored" ;;
            thermo|mzml) conf_warning INSTRUMENT "INSTRUMENT=$INSTRUMENT: $n_bruker Bruker .d folder(s) in RAW_DIR are ignored" ;;
            *) conf_error RAW_DIR "RAW_DIR holds both Bruker .d ($n_bruker) and .raw/.mzML ($(( n_thermo + n_mzml ))) data; one analysis takes one kind. Split RAW_DIR, or set INSTRUMENT to say which to use" ;;
        esac
    fi

    if [[ "$INSTRUMENT" == bruker || ( "$INSTRUMENT" == auto && $n_bruker -gt 0 ) ]]; then
        lib="$INSILICO_LIB_DIR/library-predict.predicted.speclib"
        settings="$INSILICO_LIB_DIR/library-predict.settings"
        if [[ "${GENERATE_INSILICO:-false}" == "true" ]]; then
            if [[ "${MIN_PR_CHARGE:-1}" -lt 2 ]]; then
                conf_info library_min_charge "2 (timsTOF; MIN_PR_CHARGE=${MIN_PR_CHARGE:-1} is raised for the in silico library)"
            fi
        elif [[ -f "$lib" ]]; then
            lib_charge=$(sed -n 's/^min_pr_charge=//p' "$settings" 2>/dev/null | tail -n 1) || true
            if [[ -z "$lib_charge" ]]; then
                conf_warning INSILICO_LIB_DIR "for timsTOF data DIA-NN advises a predicted library with minimum precursor charge 2; the charge range of $lib is not recorded (set GENERATE_INSILICO=true to make one)"
            elif [[ "$lib_charge" -lt 2 ]]; then
                conf_warning INSILICO_LIB_DIR "$lib was generated with minimum precursor charge $lib_charge; for timsTOF data DIA-NN advises 2 (set GENERATE_INSILICO=true, or use another INSILICO_LIB_DIR)"
            fi
        fi
    elif [[ "${SYNCHRO_PASEF:-false}" == "true" ]]; then
        conf_warning SYNCHRO_PASEF "SYNCHRO_PASEF=true only applies to Bruker timsTOF data"
    fi

    if [[ ( "$INSTRUMENT" == mzml || ( "$INSTRUMENT" == auto && $n_mzml -gt 0 && $(( n_thermo + n_bruker )) -eq 0 ) ) \
          && ( -z "${MZ_ERROR:-}" || -z "${MS1_ERROR:-}" ) ]]; then
        conf_warning MZ_ERROR "converted .mzML files: if parameter optimisation cannot infer the mass accuracies, the run stops and asks for MZ_ERROR and MS1_ERROR (ppm; e.g. 20 and 20 for ZenoTOF, 15 and 15 for timsTOF)"
    fi
}

# Checks that need the cluster (paths, Slurm) on top of the value checks in
# conf_schema.py. Problems are collected for validate_report, not fatal.
validate_config() {
    local d f n out level key msg job rc=0 lib
    local -a roots=()

    if command -v python3 >/dev/null 2>&1; then
        out=$(python3 "$SCRIPT_DIR/conf_schema.py" validate "$CONF" 2>&1) || rc=$?
        if [[ $rc -ne 0 ]]; then
            conf_warning CONF "value checks skipped; conf_schema.py failed: $out"
        else
            while IFS=$'\t' read -r level key msg; do
                case "$level" in
                    ERROR)   conf_error "$key" "$msg" ;;
                    WARNING) conf_warning "$key" "$msg" ;;
                esac
            done <<<"$out"
        fi
    else
        conf_warning CONF "python3 not found; value checks skipped"
    fi

    for f in $FASTA; do
        if [[ ! -r "$f" ]]; then
            conf_error FASTA "FASTA file not found: $f"
        fi
    done
    for f in $EXTRA_FASTAS; do
        if [[ ! -r "$f" ]]; then
            conf_error EXTRA_FASTAS "extra FASTA file not found: $f"
        fi
    done

    if [[ -n "$QC_STD_LIBRARY" ]]; then
        [[ -r "$QC_STD_LIBRARY" ]] || conf_error QC_STD_LIBRARY "library for the standards not found: $QC_STD_LIBRARY"
    else
        for f in $QC_STD_FASTA; do
            [[ -r "$f" ]] || conf_error QC_STD_FASTA "FASTA for the standards not found: $f"
        done
    fi

    lib="$INSILICO_LIB_DIR/library-predict.predicted.speclib"
    if [[ "${GENERATE_INSILICO:-false}" == "true" ]]; then
        d=$(nearest_dir "$INSILICO_LIB_DIR")
        if [[ ! -w "$d" ]]; then
            conf_error INSILICO_LIB_DIR "cannot create the in silico library: $d is not writable"
        fi
    elif [[ ! -f "$lib" ]]; then
        conf_error INSILICO_LIB_DIR "predicted library not found: $lib (set GENERATE_INSILICO=true to create it)"
    fi

    for d in ${RAW_DIRS[@]+"${RAW_DIRS[@]}"}; do
        if [[ -d "$d" ]]; then
            roots+=("$d")
        else
            conf_warning RAW_DIR "raw directory does not exist yet (will be picked up if created): $d"
        fi
    done
    if [[ ${#roots[@]} -gt 0 ]]; then
        validate_raw_data "${roots[@]}"
    fi

    if [[ -n "$OUT_DIR" ]]; then
        d=$(nearest_dir "$OUT_DIR")
        if [[ ! -w "$d" ]]; then
            conf_error OUT_DIR "OUT_DIR is not writable: $d"
        fi
        # DIA-NN is run from the config's directory with paths under OUT_DIR,
        # and the cluster's diann-linux re-parses its command line through a
        # shell (raw files are staged when their names need it; these are not).
        _re='[[:space:]()<>;&|'\''"`$\*?{}#!]'
        if [[ "$OUT_DIR" =~ $_re ]]; then
            conf_error OUT_DIR "OUT_DIR contains spaces or shell characters, which break the DIA-NN command line: $OUT_DIR"
        fi
        if [[ "$(dirname "$CONF")" =~ $_re ]]; then
            conf_error OUT_DIR "the config's directory contains spaces or shell characters, which break the DIA-NN command line: $(dirname "$CONF")"
        fi
        if [[ -f "$STATE_DIR/phase" ]]; then
            conf_info existing_phase "$(cat "$STATE_DIR/phase")"
            if [[ "${RERUN_FROM_SCRATCH:-false}" == "true" ]]; then
                conf_warning RERUN_FROM_SCRATCH "RERUN_FROM_SCRATCH=true discards the existing analysis in $OUT_DIR"
            else
                conf_warning OUT_DIR "OUT_DIR already holds an analysis (phase $(cat "$STATE_DIR/phase")); a new job resumes it"
            fi
        fi
        # The first job_id is the run's own (the interim block has another).
        job=$(grep -oP '"job_id": *"\K[0-9]+' "$STATUS_FILE" 2>/dev/null | head -n 1 || true)
        if [[ -n "$job" ]] && command -v squeue >/dev/null 2>&1 \
           && [[ -n "$(squeue -h -j "$job" -o %i 2>/dev/null || true)" ]]; then
            conf_error OUT_DIR "autodiann job $job is already queued or running for this OUT_DIR"
        fi
    fi

    if ! command -v sbatch >/dev/null 2>&1; then
        conf_error SLURM "sbatch not found; run from a Slurm login node"
    elif command -v sinfo >/dev/null 2>&1 \
         && [[ -z "$(sinfo -h -p "${SLURM_PARTITION:-research}" -o %P 2>/dev/null || true)" ]]; then
        conf_error SLURM_PARTITION "Slurm partition not found: ${SLURM_PARTITION:-research}"
    fi

    if [[ -n "${NOTIFY_EMAIL:-}" ]]; then
        if [[ -z "${SMTP_HOST:-}" ]]; then
            conf_warning SMTP_HOST "NOTIFY_EMAIL is set but SMTP_HOST is blank; no emails will be sent"
        elif [[ ! -r "${SMTP_PASSWORD_FILE:-}" && ! -r "$SCRIPT_DIR/smtp_password" \
                && -z "${SMTP_PASSWORD:-}" ]]; then
            conf_warning SMTP_PASSWORD "no SMTP password found (SMTP_PASSWORD_FILE, $SCRIPT_DIR/smtp_password or SMTP_PASSWORD); emails may fail"
        fi
    fi

    conf_info out_dir "$OUT_DIR"
    conf_info status_file "$STATUS_FILE"
}

if [[ "$VALIDATE" == "true" ]]; then
    validate_config
    validate_report && exit 0 || exit 1
fi

# ---------------------------------------------------------------------------
# Self-submission
# ---------------------------------------------------------------------------

if [[ -z "${SLURM_JOB_ID:-}" ]]; then
    CPUS="${CPUS:-40}"
    MEM_PER_CPU="${MEM_PER_CPU:-8g}"
    TIME_LIMIT="${TIME_LIMIT:-7-00:00:00}"
    SLURM_PARTITION="${SLURM_PARTITION:-research}"
    mkdir -p "$STATE_DIR"
    # If the SSH session drops mid-submit, finish anyway: ignore the hangup,
    # don't let a write to the dead terminal abort us, and record the job ID
    # in status.json before printing it, so a reconnecting client can find it.
    # Nothing goes to stdout until then (a failed buffered write could
    # otherwise leak into the status file's command substitutions).
    trap '' HUP PIPE
    echo "Submitting autodiann job (${CPUS} CPUs, ${MEM_PER_CPU}/CPU, time ${TIME_LIMIT})..." >&2 || true
    _sbatch_out=$(sbatch --parsable \
        --job-name=autodiann \
        --partition="$SLURM_PARTITION" \
        --cpus-per-task="$CPUS" \
        --mem-per-cpu="$MEM_PER_CPU" \
        --time="$TIME_LIMIT" \
        --output="$OUT_DIR/autodiann_%j.log" \
        --error="$OUT_DIR/autodiann_%j.log" \
        --export="ALL,AUTODIANN_SCRIPT_DIR=$SCRIPT_DIR" \
        "$0" "$CONF") || exit $?
    STATUS_JOB_ID="${_sbatch_out%%;*}"
    write_status queued
    echo "Submitted batch job $STATUS_JOB_ID" || true
    exit 0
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
LIB_MIN_PR_CHARGE="$MIN_PR_CHARGE"   # raised to 2 for timsTOF (see INIT)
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
INTERIM_UPDATES="${INTERIM_UPDATES:-true}"
INTERIM_MIN_FILES="${INTERIM_MIN_FILES:-3}"
INTERIM_EVERY_N_FILES="${INTERIM_EVERY_N_FILES:-1}"
PROCESS_BATCH_SIZE="${PROCESS_BATCH_SIZE:-5}"
QC_STANDARDS="${QC_STANDARDS:-}"
QC_BLANKS="${QC_BLANKS:-}"
QC_IN_FINAL="${QC_IN_FINAL:-false}"
QC_INTENSITY="${QC_INTENSITY:-ms1_signal}"
QC_STD_MIN_PRECURSORS="${QC_STD_MIN_PRECURSORS:-}"
QC_STD_MIN_PROTEINS="${QC_STD_MIN_PROTEINS:-}"
QC_STD_MIN_INTENSITY="${QC_STD_MIN_INTENSITY:-}"
QC_BLANK_MAX_PRECURSORS="${QC_BLANK_MAX_PRECURSORS:-}"
QC_BLANK_MAX_PROTEINS="${QC_BLANK_MAX_PROTEINS:-}"
QC_BLANK_MAX_INTENSITY="${QC_BLANK_MAX_INTENSITY:-}"
QC_BLANK_MAX_CARRYOVER="${QC_BLANK_MAX_CARRYOVER:-}"
QC_CARRYOVER_TOP_N="${QC_CARRYOVER_TOP_N:-100}"
QC_NOTIFY="${QC_NOTIFY:-true}"
QC_STD_LIB=""     # the standards' own library, if any (set by prepare_qc_library)
MEM_PER_CPU="${MEM_PER_CPU:-8g}"
SLURM_PARTITION="${SLURM_PARTITION:-research}"
LIB_FOR_RUNS=""   # set after empirical library generation

THREADS="${THREADS_OVERRIDE:-$((SLURM_CPUS_PER_TASK * 2))}"

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
# Defined before any step that logs (e.g. the startup .quant cleanup below).

log() {
    case "$*" in
        ERROR:*)   STATUS_ERROR="$*" ;;
        WARNING:*) STATUS_WARNING="$*" ;;
    esac
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"
}

# ---------------------------------------------------------------------------
# State directory and files
# ---------------------------------------------------------------------------

mkdir -p "$STATE_DIR"

PREPROCESS_LIST="$STATE_DIR/preprocess_files.txt"
PROCESSED_LIST="$STATE_DIR/processed_files.txt"
SIZE_SNAPSHOT="$STATE_DIR/file_sizes.txt"
TRIGGER_FILE="$STATE_DIR/trigger_final"
# Present while a finished run, restarted with new raw files, processes them
# (contains "archive" when the previous final/ is to be kept as final.<date>/).
RESUME_FLAG="$STATE_DIR/resume_final"
INTERIM_LIST="$STATE_DIR/interim_files.txt"
INTERIM_N_FILE="$STATE_DIR/interim_n"
# The files in the current interim report (INTERIM_LIST is the list of the
# report being made); STABLE_LIST the stable files at the last scan. Both are
# only read by the UI's per-file status.
INTERIM_REPORT_LIST="$STATE_DIR/interim_report_files.txt"
STABLE_LIST="$STATE_DIR/stable_files.txt"
INTERIM_LOG_DIR="$STATE_DIR/interim_logs"
STAGE_DIR="$STATE_DIR/staged"
STAGE_MAP="$STATE_DIR/staged_map.tsv"
# QC runs that were searched but are not part of the samples' analysis
# (QC_IN_FINAL=false, or standards with a library of their own).
QC_PROCESSED_LIST="$STATE_DIR/qc_processed.txt"
QC_STD_OUT="$OUT_DIR/qc/standards"
touch "$PREPROCESS_LIST" "$PROCESSED_LIST" "$SIZE_SNAPSHOT" "$QC_PROCESSED_LIST"

STATE_FILE="$STATE_DIR/phase"

# Mark the job running in status.json, and record how it ended on any exit
# other than DONE (which writes its own status).
STATUS_STARTED=$(now_iso)
write_status running

on_exit() {
    local rc=$?
    # An interim report job uses this job's staged copies, and its report is
    # of no use once this job has stopped (or made the final report).
    if declare -F cancel_interim >/dev/null; then
        cancel_interim
    fi
    if declare -F clear_staged_copies >/dev/null; then
        clear_staged_copies
    fi
    [[ $rc -eq 0 ]] && return 0
    if [[ $rc -ge 128 ]]; then
        STATUS_ERROR="Terminated by signal $(( rc - 128 )) (scancel or Slurm time limit)${STATUS_STEP:+ during: $STATUS_STEP}"
        write_status terminated "$rc"
    else
        STATUS_ERROR="${STATUS_ERROR:-Exited with status $rc${STATUS_STEP:+ during: $STATUS_STEP}}"
        write_status failed "$rc"
    fi
}
trap on_exit EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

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
LIB_MIN_PR_CHARGE='$LIB_MIN_PR_CHARGE'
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
INSTRUMENT='$INSTRUMENT'
SYNCHRO_PASEF='$SYNCHRO_PASEF'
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
QC_STANDARDS='$QC_STANDARDS'
QC_BLANKS='$QC_BLANKS'
QC_IN_FINAL='$QC_IN_FINAL'
QC_STD_LIB='$QC_STD_LIB'
QC_INTENSITY='$QC_INTENSITY'
QC_STD_MIN_PRECURSORS='$QC_STD_MIN_PRECURSORS'
QC_STD_MIN_PROTEINS='$QC_STD_MIN_PROTEINS'
QC_STD_MIN_INTENSITY='$QC_STD_MIN_INTENSITY'
QC_BLANK_MAX_PRECURSORS='$QC_BLANK_MAX_PRECURSORS'
QC_BLANK_MAX_PROTEINS='$QC_BLANK_MAX_PROTEINS'
QC_BLANK_MAX_INTENSITY='$QC_BLANK_MAX_INTENSITY'
QC_BLANK_MAX_CARRYOVER='$QC_BLANK_MAX_CARRYOVER'
QC_CARRYOVER_TOP_N='$QC_CARRYOVER_TOP_N'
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
    if [[ "$event" != "pipeline_done" && "$event" != "qc_fail" && "${VERBOSE_NOTIFICATIONS:-true}" != "true" ]]; then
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

# Characters that break a DIA-NN command line. The cluster's diann-linux is a
# wrapper that re-parses its arguments through a shell (see diann_cfg.sh), and
# the step scripts pass the file list word-split, so a raw file path holding
# any of these is processed under a staged name instead (see get_valid_files).
UNSAFE_PATH_RE='[[:space:]()<>;&|'\''"`$\*?{}#!]'
unsafe_path() { [[ "$1" =~ $UNSAFE_PATH_RE ]]; }

# Basename $1, with every character outside a plain set replaced by "_" if it
# holds an unsafe one (unchanged otherwise).
safe_base() {
    if unsafe_path "$1"; then
        printf '%s' "$1" | tr -c 'A-Za-z0-9._+=,@%:-' '_'
        echo
    else
        echo "$1"
    fi
}

# Stand-in name for a raw file whose basename is not unique across RAW_DIRS.
# Prefixed with the containing directory's name; $2="hash" additionally mixes in
# a digest of the full path, for when that prefix is itself ambiguous.
staged_name() {
    local real="$1" mode="$2" base parent
    base="$(safe_base "$(basename "$real")")"
    parent="$(basename "$(dirname "$real")")"
    parent="${parent//[^A-Za-z0-9._-]/_}"
    if [[ "$mode" == "hash" ]]; then
        printf '%s-%s__%s\n' "$parent" \
            "$(printf '%s' "$real" | md5sum | cut -c1-8)" "$base"
    else
        printf '%s__%s\n' "$parent" "$base"
    fi
}

# Instrument family of the analysis (bruker or raw-mzml; see family_of):
# fixed by INSTRUMENT, otherwise by the oldest raw file in scan file $1 (lines:
# resolved path<TAB>path as found), and recorded in $INSTRUMENT_FILE so that it
# stays the same for the rest of the run. Prints nothing while INSTRUMENT=auto
# and no raw file has been seen yet.
analysis_family() {
    local fam="" first f
    case "$INSTRUMENT" in
        bruker) fam=bruker ;;
        thermo|mzml) fam=raw-mzml ;;
        *)
            fam=$(cat "$INSTRUMENT_FILE" 2>/dev/null || true)
            if [[ -z "$fam" && -s "$1" ]]; then
                first=$(cut -f2 "$1" | while IFS= read -r f; do
                            printf '%s\t%s\n' "$(file_state "$f" | cut -d' ' -f2)" "$f"
                        done | sort -n -k1,1 | awk -F'\t' 'NR == 1 { print $2 }')
                fam=$(family_of "$(raw_kind "$first")")
            fi ;;
    esac
    if [[ -n "$fam" && "$fam" != "$(cat "$INSTRUMENT_FILE" 2>/dev/null || true)" ]]; then
        echo "$fam" > "$INSTRUMENT_FILE"
    fi
    echo "$fam"
}

# Drop from scan file $1 (as for analysis_family) the raw files of the other
# instrument family, noting them on stderr whenever that set changes.
keep_family() {
    local fam n other="$STATE_DIR/other_instrument_files.txt"
    fam=$(analysis_family "$1")
    [[ -n "$fam" ]] || return 0
    awk -F'\t' -v fam="$fam" -v drop="$1.other" '
        { f = (tolower($2) ~ /\.d$/) ? "bruker" : "raw-mzml"
          if (f == fam) print; else print $2 > drop }' "$1" > "$1.keep"
    mv -f "$1.keep" "$1"
    if [[ ! -s "$1.other" ]]; then
        rm -f "$1.other" "$other"
    elif cmp -s "$1.other" "$other"; then
        rm -f "$1.other"
    else
        n=$(wc -l < "$1.other")
        echo "[$(date '+%Y-%m-%d %H:%M:%S')] WARNING: ignoring $(( n )) raw file(s) that are" \
             "not $([[ "$fam" == bruker ]] && echo "Bruker .d" || echo ".raw/.mzML") data, like the" \
             "rest of this analysis (one analysis takes Bruker .d or .raw/.mzML, not both;" \
             "INSTRUMENT=$INSTRUMENT); list: $other" >&2
        mv -f "$1.other" "$other"
    fi
}

# Emit one path per valid raw file found across all RAW_DIRS.
#
# DIA-NN keys report run names (and, before 2.x, .quant files) on the basename
# alone, so files that share a basename across raw directories — or across
# subdirectories of one — would collide in the report and matrices. Such files
# are emitted as disambiguated paths under $STAGE_DIR instead of their real
# paths. So are files whose path holds a character that breaks the DIA-NN
# command line (unsafe_path, e.g. "run (1).raw"), under the basename made safe.
# Those paths hold a copy of the raw file only while a DIA-NN step is
# using it (see stage_in / stage_out — symlinks are not an option, as DIA-NN's
# Thermo reader cannot open .raw files through them). Files with a unique
# basename are emitted unchanged, so single-directory runs (and existing state
# files) are unaffected. Only files of the analysis's instrument family are
# emitted (keep_family).
get_valid_files() {
    local -a roots=() dupes=()
    local d f name flag scan ambiguous n_dupes=0 n_unsafe=0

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
    done < <(find_raw "${roots[@]}" | sort -z) | sort -u -t"$(printf '\t')" -k1,1 > "$scan"

    keep_family "$scan"

    # Mark each file U (basename unique across all raw dirs) or D (duplicated).
    # A unique one with an unsafe path is staged too, under its basename made
    # safe; the plain unique basenames are kept to check that name against.
    : > "$scan.plain"
    while IFS="$(printf '\t')" read -r flag f; do
        if [[ "$flag" == "U" ]] && ! unsafe_path "$f"; then
            echo "$f"
            basename "$f" >> "$scan.plain"
        else
            [[ "$flag" == "U" ]] && n_unsafe=$(( n_unsafe + 1 ))
            dupes+=("$flag"$'\t'"$f")
        fi
    done < <(awk -F'\t' '
        NR==FNR { n=split($2,p,"/"); c[p[n]]++; next }
        { n=split($2,p,"/"); printf "%s\t%s\n", (c[p[n]]>1 ? "D" : "U"), $2 }
    ' "$scan" "$scan")

    n_dupes=$(( ${#dupes[@]} - n_unsafe ))
    if [[ ${#dupes[@]} -eq 0 ]]; then
        rm -f "$scan" "$scan.plain"
        return 0
    fi

    # Assign each duplicate a staged name. The directory-name prefix is enough
    # in the common case; where it is not (identical directory names, or a
    # subdirectory layout that maps two files to the same prefix) every file in
    # that group falls back to the path-hash form, so the assignment depends
    # only on the file set and not on what is already in $STAGE_DIR.
    : > "$scan.names"
    for d in "${dupes[@]}"; do
        flag="${d%%$'\t'*}"; f="${d#*$'\t'}"
        if [[ "$flag" == "U" ]]; then
            printf '%s\t%s\n' "$(safe_base "$(basename "$f")")" "$f" >> "$scan.names"
        else
            printf '%s\t%s\n' "$(staged_name "$f" plain)" "$f" >> "$scan.names"
        fi
    done
    # A name given twice, or equal to a file's own basename, is ambiguous.
    ambiguous=$(awk -F'\t' -v plain="$scan.plain" 'FILENAME == plain {c[$1] += 2; next} {c[$1]++} END {for (n in c) if (c[n]>1) print n}' \
                    "$scan.plain" "$scan.names")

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
             "across RAW_DIR entries, and $n_unsafe have a path with spaces or shell" \
             "characters; processing them under staged names in" \
             "$STAGE_DIR (mapping: $STAGE_MAP)" >&2
    fi
    mv "$STAGE_MAP.tmp" "$STAGE_MAP"
    rm -f "$scan" "$scan.names" "$scan.plain"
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

# "<size> <mtime>" of raw file $1, which a copy made with preserved timestamps
# shares (its ctime differs, so file_state cannot be used); for a Bruker .d
# folder, the total size and newest mtime of the files inside.
copy_sig() {
    if [[ -d "$1" ]]; then
        find -L "$1" -type f -printf '%s %T@\n' | awk '
            { s += $1; t = int($2); if (t > m) m = t } END { print s + 0, m + 0 }'
    else
        stat -Lc '%s %Y' "$1"
    fi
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
        if [[ -e "$f" && ! -L "$f" \
              && "$(copy_sig "$f")" == "$(copy_sig "$src" 2>/dev/null)" ]]; then
            continue
        fi
        rm -rf "$f"
        tmp="$f.partial"
        rm -rf "$tmp"
        # Keep the source's mtimes so the copy is indistinguishable across steps.
        if ! cp -R --preserve=timestamps "$src" "$tmp" || ! mv -f "$tmp" "$f"; then
            rm -rf "$tmp"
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
        [[ "$f" == "$STAGE_DIR/"?* ]] && rm -rf "$f" "$f.partial"
    done < "$1"
    return 0
}

# Delete every staged copy (leftovers of an interrupted step, or links made by
# older versions). Keeps $STAGE_MAP, which lives outside $STAGE_DIR.
clear_staged_copies() {
    [[ -d "$STAGE_DIR" ]] && find "$STAGE_DIR" -mindepth 1 -maxdepth 1 \
        \( -type f -o -type l -o -type d \) -exec rm -rf {} +
    return 0
}

# Seconds this node's clock runs ahead of the file server's, or 0. Timestamps on
# a network filesystem come from the server, so a lagging server clock would
# make files look older than they are. Measured by writing a probe file in
# STATE_DIR, which is assumed to share a server with RAW_DIR; a lead in the
# other direction only delays files, so it is ignored.
clock_lag() {
    local probe="$STATE_DIR/.clock_probe" now ts
    now=$(date +%s)
    : > "$probe" 2>/dev/null || { echo 0; return; }
    ts=$(stat -c %Z "$probe" 2>/dev/null) || { echo 0; return; }
    rm -f "$probe"
    echo $(( now > ts ? now - ts : 0 ))
}

# "<size> <last change>" for raw file $1, where last change is the latest mtime
# or ctime in epoch seconds. ctime cannot be set by copy tools, so a copy that
# preserves the source's old mtime (cp -p, rsync -t, robocopy, Globus) still
# looks recent until it is finished. A Bruker .d is a directory whose own size
# and times do not move while the files inside it grow, so it is summed over
# its contents.
file_state() {
    if [[ -d "$1" ]]; then
        find -L "$1" -printf '%s %T@ %C@\n' 2>/dev/null | awk '
            { s += $1; t = int($2 > $3 ? $2 : $3); if (t > m) m = t }
            END { if (NR) print s + 0, m + 0; else exit 1 }'
    else
        stat -Lc '%s %Y %Z' "$1" 2>/dev/null | awk '{ print $1, ($2 > $3 ? $2 : $3) }'
    fi
}

# Raw files that are complete: non-empty, with no change to their data or
# metadata for at least FILE_STABLE_SECS, and the same size as at the previous
# scan if they were seen then. A file needs no earlier sighting, so files that
# were already in place when autodiann started are used at the first scan.
get_stable_files() {
    local now f src state size changed prev_size
    now=$(( $(date +%s) - $(clock_lag) ))
    local tmp stable
    tmp=$(mktemp "$STATE_DIR/.snapshot.XXXXXX")
    stable=$(mktemp "$STATE_DIR/.stable.XXXXXX")

    while IFS= read -r f; do
        # Staged entries are usually absent between steps; the size/times
        # that matter are the source raw file's.
        src=$(source_of "$f")
        state=$(file_state "$src") && [[ -n "$state" ]] || continue
        read -r size changed <<<"$state"
        [[ $size -gt 0 ]] || continue

        printf '%s\t%s\n' "$f" "$size" >> "$tmp"

        prev_size=$(awk -F'\t' -v p="$f" '$1==p{print $2}' "$SIZE_SNAPSHOT")

        if [[ ( -z "$prev_size" || "$size" == "$prev_size" ) \
              && $(( now - changed )) -ge $FILE_STABLE_SECS ]]; then
            echo "$f"
            echo "$f" >> "$stable"
        fi
    done < <(get_valid_files)

    mv "$tmp" "$SIZE_SNAPSHOT"
    mv "$stable" "$STABLE_LIST"
}

top_n_by_size() {
    local n="$1"; shift
    for f in "$@"; do
        size=$(file_state "$(source_of "$f")") && [[ -n "$size" ]] || continue
        printf '%s\t%s\n' "${size%% *}" "$f"
    done | sort -rn | head -n "$n" | cut -f2
}

# ---------------------------------------------------------------------------
# QC runs (blanks and standards; see qc_runs.py)
# ---------------------------------------------------------------------------

# Raw files present (stable or not) that are in neither processed list.
unprocessed_files() {
    get_valid_files | grep -vxF -f "$PROCESSED_LIST" | grep -vxF -f "$QC_PROCESSED_LIST" || true
}

# Drop from PROCESSED_LIST the runs whose raw file is no longer in RAW_DIR
# (deleted, moved out, renamed or blacklisted after it was processed): the
# interim and final steps need the raw file, and a staged one has no source
# left to copy. Their quant files stay. Skipped when no raw file is found at
# all (RAW_DIR unmounted), so an outage never empties the list.
drop_missing_runs() {
    [[ -s "$PROCESSED_LIST" ]] || return 0
    local valid kept f
    valid=$(mktemp "$STATE_DIR/.valid.XXXXXX")
    get_valid_files > "$valid"
    if [[ ! -s "$valid" ]]; then rm -f "$valid"; return 0; fi
    kept=$(mktemp "$STATE_DIR/.proclist.XXXXXX")
    while IFS= read -r f; do
        if grep -qxF -- "$f" "$valid"; then
            echo "$f" >> "$kept"
        else
            log "Raw file for processed run $(basename "$f") is no longer in RAW_DIR; leaving it out of the reports."
        fi
    done < "$PROCESSED_LIST"
    if cmp -s "$kept" "$PROCESSED_LIST"; then rm -f "$kept"; else mv "$kept" "$PROCESSED_LIST"; fi
    rm -f "$valid"
    return 0
}

qc_enabled() { [[ -n "$QC_STANDARDS$QC_BLANKS" ]]; }

# Python for qc_runs.py: the server install's omics env (pandas, pyarrow, for
# carryover) when there is one, else python3 (counts and signals only).
# SCRIPT_DIR is PREFIX/current/autodiann, where current is a symlink to
# releases/<bundle>, so PREFIX is found by trimming the path as text ("/.."
# would follow the symlink into releases/), or from the resolved path.
QC_PY=python3
for _p in "${SCRIPT_DIR%/*/*}" "$(cd "$SCRIPT_DIR/../../.." 2>/dev/null && pwd)"; do
    if [[ -n "$_p" && -x "$_p/envs/omics/bin/python" ]]; then
        QC_PY="$_p/envs/omics/bin/python"
        break
    fi
done

# Paths on stdin -> "kind<TAB>path" (kind: sample, standard or blank).
qc_classify() {
    if qc_enabled; then
        python3 "$SCRIPT_DIR/qc_runs.py" classify --env "$ENV_FILE"
    else
        awk '{ print "sample\t" $0 }'
    fi
}

# Paths on stdin that belong in the samples' analysis (parameter optimisation,
# empirical library, interim and final reports): samples, plus QC runs when
# QC_IN_FINAL=true, except standards searched with a library of their own.
analysis_filter() {
    qc_classify | awk -F'\t' -v inc="$QC_IN_FINAL" -v own="${QC_STD_LIB:+1}" '
        $1 == "sample" || (inc == "true" && ($1 == "blank" || ($1 == "standard" && own != "1"))) {
            sub(/^[^\t]*\t/, ""); print }'
}

# Standards with a library of their own: QC_STD_LIBRARY as given, or one
# predicted from QC_STD_FASTA into $INSILICO_LIB_DIR/qc_standards/. With $1 =
# generate, that library is made if missing or if the FASTA list changed;
# otherwise only QC_STD_LIB is set.
prepare_qc_library() {
    local dir lib want have
    QC_STD_LIB=""
    [[ -n "$QC_STANDARDS" ]] || return 0
    if [[ -n "$QC_STD_LIBRARY" ]]; then
        QC_STD_LIB="$QC_STD_LIBRARY"
    elif [[ -n "$QC_STD_FASTA" ]]; then
        dir="$INSILICO_LIB_DIR/qc_standards"
        lib="$dir/library-predict.predicted.speclib"
        want="$QC_STD_FASTA $EXTRA_FASTAS"
        have=$(sed -n 's/^fasta=//p' "$dir/library-predict.settings" 2>/dev/null | tail -n 1) || true
        if [[ "${1:-}" == "generate" && ( ! -f "$lib" || "$have" != "${want% }" ) ]]; then
            log "Generating the in silico library for the QC standards from $QC_STD_FASTA..."
            if [[ "$(cat "$INSTRUMENT_FILE" 2>/dev/null)" == "bruker" && "$MIN_PR_CHARGE" -lt 2 ]]; then
                LIB_MIN_PR_CHARGE=2
            fi
            set_step "Generating the QC standards' library"
            write_env_file
            QC_LIB_FASTA="$QC_STD_FASTA" QC_LIB_DIR="$dir" bash "$SCRIPT_DIR/gen_insilico.sh"
        fi
        QC_STD_LIB="$lib"
    fi
    if [[ -n "$QC_STD_LIB" && "${1:-}" == "generate" ]]; then
        log "QC standards are searched with their own library: $QC_STD_LIB"
    fi
    write_env_file
}

# Record the QC runs of batch list $1, searched into report dir $2: one row
# each in OUT_DIR/qc/runs.tsv, and an email for each that fails its checks.
qc_ingest() {
    local list="$1" dir="$2" out status run kind fails alert
    [[ -s "$list" ]] || return 0
    if ! out=$("$QC_PY" "$SCRIPT_DIR/qc_runs.py" ingest --env "$ENV_FILE" --batch "$list" \
                --report-dir "$dir" 2>>"$STATE_DIR/qc.log"); then
        log "WARNING: QC metrics could not be recorded (see $STATE_DIR/qc.log)"
        return 0
    fi
    while IFS=$'\t' read -r status run kind fails alert; do
        [[ -n "$run" ]] || continue
        case "$status" in
            fail) log "WARNING: QC $kind $run failed: $fails"
                  if [[ "$QC_NOTIFY" == "true" && -n "$alert" ]]; then
                      send_notify qc_fail --details "$alert"
                  fi ;;
            pass) log "QC $kind $run passed" ;;
            *)    log "QC $kind $run recorded${fails:+ ($fails)}" ;;
        esac
    done <<<"$out"
    return 0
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

# Next phase once search parameters are known: WAITING_FOR_EMP to build the
# empirical library, or straight to PROCESSING with the in silico library.
# After parameter optimisation: warn if SCAN_WINDOW or MZ_ERROR could not be
# inferred. For .mzML files stop instead: converted files carry no instrument
# settings for DIA-NN to fall back on, so searching on with blank values is
# unsafe.
check_opt_params() {
    [[ -z "$SCAN_WINDOW" || -z "$MZ_ERROR" ]] || return 0
    log "WARNING: could not parse parameters from opt log." \
        "Check $STATE_DIR/opt_params.log for 'Averaged recommended settings'." \
        "Set SCAN_WINDOW and MZ_ERROR manually in config to proceed."
    if [[ -z "$MZ_ERROR" ]] && ! grep -qviE '\.mzml$' "$OPT_FILE_LIST"; then
        log "ERROR: these are .mzML files, which carry no instrument settings for" \
            "DIA-NN to fall back on. Set MZ_ERROR and MS1_ERROR (ppm; e.g. 20 and 20" \
            "for ZenoTOF, 10 and 10 for Orbitrap, 15 and 15 for timsTOF) in the config," \
            "and SCAN_WINDOW if known, then restart." >&2
        set_phase "WAITING_FOR_PARAMS"
        exit 1
    fi
}

set_phase_after_params() {
    if [[ "$USE_EMPIRICAL_FOR_RUNS" == "true" ]]; then
        set_phase "WAITING_FOR_EMP"
    else
        resolve_lib_for_runs
        write_env_file
        set_phase "PROCESSING"
    fi
}

# Follow-up scripts (e.g. analysis or inspection jobs queued by autodiann-ui).
# They usually sbatch a job of their own, so this job's Slurm variables (which
# sbatch would inherit) are removed.
#
# run_hooks <dir> once|always
#   once:   (on_done/, run when the pipeline reaches DONE) a script that
#           succeeds moves to <dir>/done/; one that fails stays, so it runs
#           again if the pipeline is resumed.
#   always: scripts stay and run every time; a failure is logged and otherwise
#           ignored. (The on_interim/ scripts work this way, but are run by
#           the interim report's own job, interim_quant.sh.)
run_hooks() {
    local d="$1" mode="$2" f
    for f in "$d"/*.sh; do
        [[ -f "$f" ]] || continue
        log "Running follow-up $(basename "$f")"
        if ( for _v in $(compgen -e); do
                 case "$_v" in SLURM_*|SBATCH_*) unset "$_v" ;; esac
             done
             bash "$f" ) 2>&1; then
            if [[ "$mode" == "once" ]]; then
                mkdir -p "$d/done" && mv -f "$f" "$d/done/"
            fi
        elif [[ "$mode" == "once" ]]; then
            log "WARNING: follow-up $(basename "$f") failed; it runs again if this pipeline is resumed"
        else
            log "WARNING: follow-up $(basename "$f") failed (interim; runs again after the next interim report)"
        fi
    done
    return 0
}

# Interim cross-run quantitation: refresh OUT_DIR/interim/ from the .quant
# files of every run processed so far (no MBR, no raw-file search), then run
# the on_interim/ follow-ups, so results can be reviewed while acquisition
# continues. The report is made by a Slurm job of its own (interim_quant.sh)
# with half this job's CPUs, so per-run searching carries on meanwhile; one
# such job at a time, and the next one takes every run processed by then.
#
# Called in PROCESSING before each batch and at each poll. Skipped while an
# interim job is queued or running, while there are fewer than
# INTERIM_MIN_FILES processed runs or fewer than INTERIM_EVERY_N_FILES new ones
# since the last interim job, and once every expected run is processed (the
# final report is next). A failure is logged and never stops the pipeline.
INTERIM_LOGGED_JOB=""
maybe_run_interim() {
    [[ "$INTERIM_UPDATES" == "true" ]] || return 0
    local n last state
    state=$(interim_state)
    [[ "$state" == queued || "$state" == running ]] && return 0
    log_interim_result "$state"

    [[ -f "$TRIGGER_FILE" ]] && return 0
    n=$(count_lines "$PROCESSED_LIST")
    n=${n:-0}
    [[ $n -ge $TOTAL_FILES_EXPECTED ]] && return 0
    # Runs in the last interim job: after a failure, the next one waits for
    # new runs; a cancelled one (the main job stopped) is redone at once from
    # the last report that was written.
    if [[ "$state" == cancelled ]]; then
        last=$(cat "$INTERIM_N_FILE" 2>/dev/null)
    else
        last=$(count_lines "$INTERIM_LIST")
    fi
    [[ "$last" =~ ^[0-9]+$ ]] || last=0
    [[ $n -ge $INTERIM_MIN_FILES ]] || return 0
    [[ $(( n - last )) -ge $INTERIM_EVERY_N_FILES ]] || return 0
    submit_interim "$n"
    return 0
}

# Log once how the last interim job ended ($1: its state).
log_interim_result() {
    local j
    j=$(interim_job_id)
    [[ -n "$j" && "$j" != "$INTERIM_LOGGED_JOB" ]] || return 0
    INTERIM_LOGGED_JOB="$j"
    case "$1" in
        idle)      log "Interim report updated by job $j: $OUT_DIR/interim/report.parquet ($(cat "$INTERIM_N_FILE" 2>/dev/null) files)"
                   # A later success supersedes an earlier interim failure.
                   if [[ "$STATUS_WARNING" == *"interim report job"* ]]; then
                       STATUS_WARNING=""
                   fi ;;
        failed)    log "WARNING: interim report job $j failed; per-run processing continues (log: $INTERIM_LOG_DIR/interim_$j.log)" ;;
        cancelled) log "Interim report job $j was cancelled" ;;
    esac
    # Never fail: the caller runs under set -e.
    return 0
}

# Queue an interim report job for the $1 runs processed so far.
submit_interim() {
    local n="$1" cpus threads out tmp
    drop_missing_runs
    n=$(count_lines "$PROCESSED_LIST")
    cp "$PROCESSED_LIST" "$INTERIM_LIST"
    # The job reads this job's staged copies, kept until the final step (or
    # exit), so each colliding file is copied once rather than at every
    # interim report; stage_in skips copies that are already in place.
    stage_in "$INTERIM_LIST"
    cpus=$(( ${SLURM_CPUS_PER_TASK:-2} / 2 ))
    [[ $cpus -ge 1 ]] || cpus=1
    threads=$(( THREADS / 2 ))
    [[ $threads -ge 1 ]] || threads=1
    mkdir -p "$INTERIM_LOG_DIR"
    # This job's Slurm variables would otherwise be inherited by the new job.
    if out=$( for _v in $(compgen -e); do
                  case "$_v" in (SLURM_*|SBATCH_*) unset "$_v" ;; esac
              done
              sbatch --parsable \
                  --job-name=autodiann-interim \
                  --partition="$SLURM_PARTITION" \
                  --cpus-per-task="$cpus" \
                  --mem-per-cpu="$MEM_PER_CPU" \
                  --time=1-00:00:00 \
                  --output="$INTERIM_LOG_DIR/interim_%j.log" \
                  --error="$INTERIM_LOG_DIR/interim_%j.log" \
                  --export="ALL,AUTODIANN_SCRIPT_DIR=$SCRIPT_DIR,AUTODIANN_ENV_FILE=$ENV_FILE,AUTODIANN_THREADS=$threads" \
                  "$SCRIPT_DIR/interim_quant.sh" "$STATE_DIR" 2>&1 ); then
        out="${out%%;*}"
        tmp="$INTERIM_STATUS.tmp.$$"
        printf '{"state": "queued", "job_id": "%s", "files": %d, "started_at": "", "finished_at": ""}\n' \
            "$out" "$n" > "$tmp" && mv -f "$tmp" "$INTERIM_STATUS"
        log "Interim report ($n files, no MBR) queued as job $out ($cpus CPUs)"
    else
        # Not retried until another run is processed (INTERIM_LIST now
        # counts these runs), so a broken sbatch is not hammered every poll.
        tmp="$INTERIM_STATUS.tmp.$$"
        printf '{"state": "failed", "job_id": "", "files": %d, "started_at": "", "finished_at": "%s"}\n' \
            "$n" "$(now_iso)" > "$tmp" && mv -f "$tmp" "$INTERIM_STATUS"
        log "WARNING: could not queue the interim report job: $out"
    fi
    write_status running
}

# Cancel a queued or running interim report job (when this job stops).
cancel_interim() {
    local j
    case "$(grep -oP '"state": *"\K[a-z]+' "$INTERIM_STATUS" 2>/dev/null || true)" in
        queued|running) ;;
        *) return 0 ;;
    esac
    j=$(interim_job_id)
    [[ -n "$j" ]] && scancel "$j" 2>/dev/null && log "Cancelled interim report job $j"
    # Recorded here too: a job that had not started never records it, and a
    # running one's TERM trap may not have run by the time this job looks.
    sed -i -E 's/"state": "(queued|running)"/"state": "cancelled"/' "$INTERIM_STATUS" 2>/dev/null
    return 0
}

# Files $@ oldest first by the raw file's last change (for a Bruker .d, that
# of the newest file inside it), so a backlog is searched in acquisition order
# and interim reports grow in that order.
oldest_first() {
    local f t
    for f in "$@"; do
        t=$(file_state "$(source_of "$f")") || t=""
        t=${t#* }
        printf '%s\t%s\n' "${t:-0}" "$f"
    done | sort -s -n -k1,1 | cut -f2-
}

# ---------------------------------------------------------------------------
# Phase management
# ---------------------------------------------------------------------------

get_phase() { cat "$STATE_FILE" 2>/dev/null || echo "INIT"; }
set_phase() {
    echo "$1" > "$STATE_FILE"
    log "Phase → $1"
    STATUS_STEP=""
    write_status running
}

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
# them; drop any left by an interrupted step now (on_exit does so on any exit).
clear_staged_copies

# An interim report job left by an earlier job that died without cleaning up
# is stopped; one interrupted mid-write leaves its outputs in interim/.new/.
cancel_interim
rm -rf "$OUT_DIR/interim/.new"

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
    rm -rf "$OUT_DIR/interim"
    rm -f "$INTERIM_LIST" "$INTERIM_N_FILE" "$STATE_DIR/interim_updated_at" "$INTERIM_REPORT_LIST" \
          "$INTERIM_STATUS"
    rm -rf "$INTERIM_LOG_DIR"

    # Parameter and empirical-library logs, file lists
    rm -f "$STATE_DIR/opt_params.log" "$STATE_DIR/opt_files.txt" \
          "$STATE_DIR/empirical.log"  "$STATE_DIR/emp_files.txt" \
          "$STATE_DIR/diann_env.sh"

    # Staged copies of duplicate raw filenames and their mapping — rebuilt on scan
    rm -rf "$STAGE_DIR"
    rm -f "$STAGE_MAP"

    # Instrument family, fixed by the first raw file seen — decided afresh
    rm -f "$INSTRUMENT_FILE" "$STATE_DIR/other_instrument_files.txt"

    # Tracking lists and phase — resets state machine to INIT
    rm -rf "$OUT_DIR/qc"
    > "$QC_PROCESSED_LIST"
    > "$PREPROCESS_LIST"
    > "$PROCESSED_LIST"
    > "$SIZE_SNAPSHOT"
    rm -f "$STATE_FILE" "$RESUME_FLAG"

    log "Scratch reset complete."
fi

# Recover params inferred during a previous run so that a restart doesn't
# overwrite SCAN_WINDOW / MZ_ERROR / MS1_ERROR / LIB_FOR_RUNS with the blank
# defaults from the config file. Safe no-op on the very first run, and after
# RERUN_FROM_SCRATCH (which removes the logs first), so only config values apply.
infer_params_from_log
resolve_lib_for_runs
write_env_file

# Which library the QC standards use (made after INIT, below).
prepare_qc_library

# Phase the job starts in (the revalidation below may move it back).
START_PHASE=$(get_phase)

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

if [[ -s "$QC_PROCESSED_LIST" ]]; then
    _tmp_ql=$(mktemp "$STATE_DIR/.qclist.XXXXXX")
    while IFS= read -r f; do
        if has_quant "$OUT_DIR/runs/temp" "$f" || has_quant "$QC_STD_OUT/temp" "$f"; then
            echo "$f" >> "$_tmp_ql"
        else
            log "Quant missing for QC run $(basename "$f") — will re-process."
        fi
    done < "$QC_PROCESSED_LIST"
    mv "$_tmp_ql" "$QC_PROCESSED_LIST"
fi

# Runs whose raw file was removed since they were processed.
[[ "$RERUN_FINAL_ONLY" == "true" ]] || drop_missing_runs

# ---- Raw files added after the run finished --------------------------------
# A plain restart of a finished run (or one stopped in the final step) with
# new raw files, or with quant files to redo, goes back to PROCESSING: only the
# runs not processed yet are searched (QC runs checked as usual), then the
# final step is redone over all of them, whatever TOTAL_FILES_EXPECTED says.
# The previous final/ stays in place until that step, which first moves it
# to final.<date>/.

if [[ "$RERUN_FINAL_ONLY" != "true" && ( "$START_PHASE" == "FINAL" || "$START_PHASE" == "DONE" ) ]]; then
    _n_new=$(unprocessed_files | wc -l | tr -d ' ')
    if [[ $_n_new -gt 0 || "$(get_phase)" == "PROCESSING" ]]; then
        log "Restarted after the $( [[ "$START_PHASE" == "DONE" ]] && echo "run finished" || echo "final step started"):" \
            "$_n_new raw file(s) not processed yet. Processing them, then redoing the final step."
        if [[ "$START_PHASE" == "DONE" ]]; then echo archive > "$RESUME_FLAG"; else : > "$RESUME_FLAG"; fi
        set_phase "PROCESSING"
    fi
fi

# ---- RERUN_FINAL_ONLY override ---------------------------------------------

if [[ "$RERUN_FINAL_ONLY" == "true" ]]; then
    log "RERUN_FINAL_ONLY=true: jumping directly to final MBR + quantitation."
    infer_params_from_log
    resolve_lib_for_runs
    get_valid_files | analysis_filter > "$PROCESSED_LIST"
    write_env_file
    set_phase "FINAL"
fi

# ---- INIT ------------------------------------------------------------------

if [[ "$(get_phase)" == "INIT" ]]; then
    # Decide the instrument family from the raw files already present (a
    # scan records it in $INSTRUMENT_FILE), for the library settings below.
    get_valid_files > /dev/null
    _family=$(cat "$INSTRUMENT_FILE" 2>/dev/null || true)
    log "Instrument: ${_family:-not known yet (no raw files)} (INSTRUMENT=$INSTRUMENT)"
    if [[ "$_family" == "bruker" && "$SYNCHRO_PASEF" == "true" ]]; then
        log "Synchro-PASEF: searching with --quant-tims-sum"
    fi

    if [[ "$GENERATE_INSILICO" == "true" ]]; then
        # DIA-NN: always use minimum precursor charge 2 in predicted libraries
        # for timsTOF data.
        if [[ "$_family" == "bruker" && "$MIN_PR_CHARGE" -lt 2 ]]; then
            LIB_MIN_PR_CHARGE=2
            log "timsTOF data: generating the in silico library with minimum precursor" \
                "charge 2 (MIN_PR_CHARGE=$MIN_PR_CHARGE), as DIA-NN advises."
        elif [[ -z "$_family" && "$MIN_PR_CHARGE" -lt 2 ]]; then
            log "WARNING: no raw files yet, so the instrument is not known; the in silico" \
                "library uses MIN_PR_CHARGE=$MIN_PR_CHARGE. For timsTOF data set INSTRUMENT=bruker" \
                "(the library then uses minimum charge 2)."
        fi
        write_env_file
        log "Running in silico library generation..."
        set_step "Generating in silico library"
        bash "$SCRIPT_DIR/gen_insilico.sh"
    else
        PREDICTED_LIB="$INSILICO_LIB_DIR/library-predict.predicted.speclib"
        if [[ ! -f "$PREDICTED_LIB" ]]; then
            log "ERROR: GENERATE_INSILICO=false but predicted library not found: $PREDICTED_LIB" >&2
            exit 1
        fi
        log "Using existing in silico library: $PREDICTED_LIB"
        if [[ "$_family" == "bruker" ]]; then
            _lib_charge=$(sed -n 's/^min_pr_charge=//p' "$INSILICO_LIB_DIR/library-predict.settings" 2>/dev/null | tail -n 1) || true
            if [[ -z "$_lib_charge" || "$_lib_charge" -lt 2 ]]; then
                log "WARNING: timsTOF data, but the in silico library's minimum precursor charge" \
                    "is ${_lib_charge:-not recorded}; DIA-NN advises 2 (GENERATE_INSILICO=true makes one)."
            fi
        fi
    fi

    # Skip parameter optimisation if both values are already set in config.
    if [[ -n "$SCAN_WINDOW" && -n "$MZ_ERROR" ]]; then
        log "SCAN_WINDOW and MZ_ERROR already set in config; skipping parameter optimisation."
        write_env_file
        set_phase_after_params
    else
        set_phase "WAITING_FOR_PARAMS"
    fi
fi

# ---- QC runs ----------------------------------------------------------------

if qc_enabled; then
    log "QC runs: standards '${QC_STANDARDS}', blanks '${QC_BLANKS}'" \
        "($([[ "$QC_IN_FINAL" == "true" ]] && echo "included in" || echo "kept out of") the final report)"
    prepare_qc_library generate
    if ! "$QC_PY" -c 'import pandas, pyarrow' 2>/dev/null; then
        log "WARNING: pandas/pyarrow not found for $QC_PY; QC blank carryover is not computed"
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
            set_phase_after_params
            continue
        fi

        mapfile -t stable_files < <(get_stable_files | analysis_filter)
        n_stable="${#stable_files[@]}"
        log "WAITING_FOR_PARAMS: $n_stable / $PARAM_OPT_MIN_FILES stable files present."

        if [[ $n_stable -ge $PARAM_OPT_MIN_FILES ]]; then
            OPT_FILE_LIST="$STATE_DIR/opt_files.txt"
            mapfile -t opt_files < <(top_n_by_size "$PARAM_OPT_MIN_FILES" "${stable_files[@]}")
            printf '%s\n' "${opt_files[@]}" > "$OPT_FILE_LIST"
            set_phase "OPT_RUNNING"
            log "Running parameter optimisation (${#opt_files[@]} files)..."
            set_step "Optimising search parameters (${#opt_files[@]} files)"
            stage_in "$OPT_FILE_LIST"
            bash "$SCRIPT_DIR/opt_params.sh" "$OPT_FILE_LIST" \
                2>&1 | tee "$STATE_DIR/opt_params.log"
            stage_out "$OPT_FILE_LIST"
            warn_failed_loads "$STATE_DIR/opt_params.log"
            infer_params_from_log
            check_opt_params
            write_env_file
            send_notify opt_done
            set_phase_after_params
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
        set_step "Optimising search parameters ($(count_lines "$OPT_FILE_LIST") files)"
        stage_in "$OPT_FILE_LIST"
        bash "$SCRIPT_DIR/opt_params.sh" "$OPT_FILE_LIST" \
            2>&1 | tee "$STATE_DIR/opt_params.log"
        stage_out "$OPT_FILE_LIST"
        warn_failed_loads "$STATE_DIR/opt_params.log"
        infer_params_from_log
        check_opt_params
        write_env_file
        send_notify opt_done
        set_phase_after_params
        continue
        ;;

    # -----------------------------------------------------------------------
    WAITING_FOR_EMP)
        # Only the empirical library needs this phase (a run started with
        # USE_EMPIRICAL_FOR_RUNS=true and resumed with false moves on).
        if [[ "$USE_EMPIRICAL_FOR_RUNS" != "true" ]]; then
            set_phase_after_params
            continue
        fi

        mapfile -t stable_files < <(get_stable_files | analysis_filter)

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
            set_step "Pre-processing ${#to_preprocess[@]} file(s) with the in silico library"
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
            set_phase "EMP_RUNNING"
            log "Running empirical library generation (${#emp_files[@]} files, reusing .quant files)..."
            set_step "Generating empirical library (${#emp_files[@]} files)"
            stage_in "$EMP_FILE_LIST"
            bash "$SCRIPT_DIR/gen_empirical.sh" "$EMP_FILE_LIST" \
                2>&1 | tee "$STATE_DIR/empirical.log"
            stage_out "$EMP_FILE_LIST"
            infer_params_from_log
            resolve_lib_for_runs
            write_env_file
            send_notify emp_done
            set_phase "PROCESSING"
            continue
        fi
        ;;

    # -----------------------------------------------------------------------
    EMP_RUNNING)
        if [[ "$USE_EMPIRICAL_FOR_RUNS" != "true" ]]; then
            set_phase_after_params
            continue
        fi
        EMP_FILE_LIST="$STATE_DIR/emp_files.txt"
        if [[ ! -f "$EMP_FILE_LIST" ]]; then
            log "WARNING: EMP_RUNNING but emp_files.txt missing; resetting to WAITING_FOR_EMP."
            set_phase "WAITING_FOR_EMP"
            continue
        fi
        log "Restarting empirical library generation (reusing available .quant files)..."
        set_step "Generating empirical library ($(count_lines "$EMP_FILE_LIST") files)"
        stage_in "$EMP_FILE_LIST"
        bash "$SCRIPT_DIR/gen_empirical.sh" "$EMP_FILE_LIST" \
            2>&1 | tee "$STATE_DIR/empirical.log"
        stage_out "$EMP_FILE_LIST"
        infer_params_from_log
        resolve_lib_for_runs
        write_env_file
        send_notify emp_done
        set_phase "PROCESSING"
        continue
        ;;

    # -----------------------------------------------------------------------
    PROCESSING)
        # Queue an interim report of everything processed so far (its own
        # job, so searching carries on). Checked before each batch, so a
        # restarted run reports the runs it had already searched straight
        # away, and at every poll once caught up.
        maybe_run_interim

        mapfile -t stable_files < <(get_stable_files)
        # Files for the samples' analysis (QC runs may be kept out of it);
        # TOTAL_FILES_EXPECTED counts these.
        mapfile -t analysis_stable < <(printf '%s\n' ${stable_files[@]+"${stable_files[@]}"} | analysis_filter)

        n_stable="${#analysis_stable[@]}"

        # Stable files not yet processed, searched in batches of at most
        # PROCESS_BATCH_SIZE (0: all at once), oldest first. One DIA-NN call
        # per batch loads the library once for the batch; smaller batches let
        # interim reports follow a backlog (e.g. a folder of finished runs).
        mapfile -t to_process < <(
            for f in ${stable_files[@]+"${stable_files[@]}"}; do
                grep -qxF "$f" "$PROCESSED_LIST" || grep -qxF "$f" "$QC_PROCESSED_LIST" || echo "$f"
            done
        )
        n_waiting=${#to_process[@]}
        if [[ $n_waiting -gt 0 ]]; then
            if [[ $PROCESS_BATCH_SIZE -gt 0 && $n_waiting -gt $PROCESS_BATCH_SIZE ]]; then
                mapfile -t to_process < <(oldest_first "${to_process[@]}" | head -n "$PROCESS_BATCH_SIZE")
            fi
            PROC_BATCH="$STATE_DIR/process_batch.txt"
            printf '%s\n' "${to_process[@]}" > "$PROC_BATCH"
            if [[ $n_waiting -gt ${#to_process[@]} ]]; then
                log "Processing: ${#to_process[@]} of $n_waiting waiting file(s)."
                set_step "Processing ${#to_process[@]} file(s), $(( n_waiting - ${#to_process[@]} )) more waiting"
            else
                log "Processing: ${#to_process[@]} file(s)."
                set_step "Processing ${#to_process[@]} file(s)"
            fi
            stage_in "$PROC_BATCH"
            # Standards with a library of their own are searched apart, into
            # $QC_STD_OUT; the rest (samples, blanks, other standards) together.
            QC_STD_BATCH="$STATE_DIR/process_batch_qc_std.txt"
            MAIN_BATCH="$STATE_DIR/process_batch_main.txt"
            if [[ -n "$QC_STD_LIB" ]]; then
                qc_classify < "$PROC_BATCH" | awk -F'\t' '$1 == "standard" { sub(/^[^\t]*\t/, ""); print }' > "$QC_STD_BATCH"
                grep -vxF -f "$QC_STD_BATCH" "$PROC_BATCH" > "$MAIN_BATCH" || true
            else
                : > "$QC_STD_BATCH"
                cp "$PROC_BATCH" "$MAIN_BATCH"
            fi
            if [[ -s "$MAIN_BATCH" ]]; then
                bash "$SCRIPT_DIR/process_run.sh" "$MAIN_BATCH"
            fi
            if [[ -s "$QC_STD_BATCH" ]]; then
                log "Searching $(wc -l < "$QC_STD_BATCH") QC standard(s) with their own library"
                RUN_LIB="$QC_STD_LIB" RUN_OUT="$QC_STD_OUT" RUN_LABEL_FREE=1 \
                    bash "$SCRIPT_DIR/process_run.sh" "$QC_STD_BATCH"
            fi
            # With interim updates the batch's staged copies stay for the
            # interim and final steps (removed by the final step or on exit).
            [[ "$INTERIM_UPDATES" == "true" ]] || stage_out "$PROC_BATCH"
            analysis_filter < "$PROC_BATCH" > "$STATE_DIR/process_batch_analysis.txt"
            cat "$STATE_DIR/process_batch_analysis.txt" >> "$PROCESSED_LIST"
            grep -vxF -f "$STATE_DIR/process_batch_analysis.txt" "$PROC_BATCH" >> "$QC_PROCESSED_LIST" || true
            if qc_enabled; then
                qc_ingest "$MAIN_BATCH" "$OUT_DIR/runs"
                qc_ingest "$QC_STD_BATCH" "$QC_STD_OUT"
                write_status running
            fi
            continue
        fi

        log "PROCESSING: $n_stable / $TOTAL_FILES_EXPECTED stable files$( [[ ${#stable_files[@]} -gt $n_stable ]] && echo " (+ $(( ${#stable_files[@]} - n_stable )) QC runs, not counted)")."

        if [[ -f "$TRIGGER_FILE" ]]; then
            log "Manual trigger detected (crossrun.sh). Proceeding to final quantitation."
            rm -f "$TRIGGER_FILE"
            send_notify processing_done --n-files "$n_stable"
            set_phase "FINAL"
            continue
        fi

        # Resumed after the run finished: done once every raw file present
        # (including ones still being written) has been processed.
        if [[ -f "$RESUME_FLAG" && $(unprocessed_files | wc -l) -eq 0 ]]; then
            log "Files added since the run finished are processed ($n_stable files)."
            if [[ "$SKIP_FINAL_QUANT" == "true" ]]; then
                rm -f "$RESUME_FLAG"
                log "SKIP_FINAL_QUANT=true — skipping final step."
                set_phase "DONE"
            else
                send_notify processing_done --n-files "$n_stable"
                set_phase "FINAL"
            fi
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
        if [[ "$(cat "$RESUME_FLAG" 2>/dev/null)" == "archive" && -d "$OUT_DIR/final" ]]; then
            _arch="$OUT_DIR/final.$(date +%Y%m%d-%H%M%S)"
            mv "$OUT_DIR/final" "$_arch"
            log "Previous final report moved to $_arch"
        fi
        rm -f "$RESUME_FLAG"
        FINAL_FILE_LIST="$STATE_DIR/final_files.txt"
        drop_missing_runs
        cp "$PROCESSED_LIST" "$FINAL_FILE_LIST"
        n_final=$(wc -l < "$FINAL_FILE_LIST")
        log "Running final MBR + quantitation ($n_final files)..."
        set_step "Final quantitation ($n_final files)"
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
        run_hooks "$STATE_DIR/on_done" once
        write_status done 0
        exit 0
        ;;

    *)
        log "ERROR: unknown phase '$phase'" >&2
        exit 1
        ;;
    esac

    set_step "Waiting for raw files (next scan in ${POLL_INTERVAL}s)"
    sleep "$POLL_INTERVAL"
done
