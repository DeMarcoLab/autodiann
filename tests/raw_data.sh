#!/bin/bash
# tests/raw_data.sh — checks autodiann.sh's raw-data handling on a fake tree:
# which files count as raw data, the instrument family of an analysis, and
# staging of duplicate-named Bruker .d folders. Needs Bash 4 and GNU tools, so
# run it on the cluster:  bash tests/raw_data.sh
# Exit status 0 when every check passes.

set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
fails=0

# Load the named functions from autodiann.sh without running the script.
load() {
    local fn
    for fn in "$@"; do
        eval "$(awk -v f="$fn" '$0 ~ "^"f"\\(\\) \\{" {on=1} on {print} on && /^}/ {exit}' "$HERE/autodiann.sh")"
        declare -F "$fn" >/dev/null || { echo "cannot load $fn"; exit 2; }
    done
}
load raw_kind family_of passes_lists file_is_valid find_raw file_state copy_sig \
     analysis_family keep_family unsafe_path safe_base staged_name get_valid_files source_of \
     stage_in stage_out clear_staged_copies
eval "$(grep '^UNSAFE_PATH_RE=' "$HERE/autodiann.sh")"
log() { echo "log: $*"; }

check() {  # check <description> <expected> <actual>
    if [[ "$2" == "$3" ]]; then
        echo "ok   $1"
    else
        echo "FAIL $1: expected '$2', got '$3'"
        fails=$(( fails + 1 ))
    fi
}

# --- fake raw data ---------------------------------------------------------
R1="$T/raw1"; R2="$T/raw2"
mkdir -p "$R1/sub" "$R2"
mkdir -p "$R1/A.d" "$R2/A.d" "$R1/agilent.d" "$R1/waters.raw"
echo tdf > "$R1/A.d/analysis.tdf"; head -c 5000 /dev/urandom > "$R1/A.d/analysis.tdf_bin"
echo tdf > "$R2/A.d/analysis.tdf"; head -c 7000 /dev/urandom > "$R2/A.d/analysis.tdf_bin"
echo x > "$R1/agilent.d/AcqData"
echo x > "$R1/waters.raw/_FUNC001.DAT"
echo raw > "$R1/B.RAW"
echo mz > "$R1/sub/C.mzML"
echo mz > "$R1/D.mzml"

check "raw_kind bruker .d"       bruker      "$(raw_kind "$R1/A.d")"
check "raw_kind agilent .d"      unsupported "$(raw_kind "$R1/agilent.d")"
check "raw_kind waters folder"   ""          "$(raw_kind "$R1/waters.raw")"
check "raw_kind upper-case .RAW" thermo      "$(raw_kind "$R1/B.RAW")"
check "raw_kind .mzML"           mzml        "$(raw_kind "$R1/sub/C.mzML")"
check "raw_kind other file"      ""          "$(raw_kind "$R1/A.d/analysis.tdf")"
check "family_of thermo"         raw-mzml    "$(family_of thermo)"

WHITELIST=""; BLACKLIST="D."
file_is_valid "$R1/D.mzml" && r=yes || r=no
check "BLACKLIST applies"        no  "$r"
file_is_valid "$R1/agilent.d" && r=yes || r=no
check "agilent .d not valid"     no  "$r"
BLACKLIST=""

found=$(find_raw "$R1" "$R2" | tr '\0' '\n' | sed "s|$T/||" | sort | tr '\n' ' ')
check "find_raw lists"  "raw1/A.d raw1/B.RAW raw1/D.mzml raw1/agilent.d raw1/sub/C.mzML raw2/A.d " "$found"

# --- instrument family -----------------------------------------------------
OUT_DIR="$T/out"; STATE_DIR="$OUT_DIR/.autodiann_state"; mkdir -p "$STATE_DIR"
INSTRUMENT_FILE="$STATE_DIR/instrument"
STAGE_DIR="$STATE_DIR/staged"; STAGE_MAP="$STATE_DIR/staged_map.tsv"
RAW_DIRS=("$R1" "$R2")

# The oldest file decides: make the .raw/.mzML files older than the .d data.
touch -d '2 days ago' "$R1/B.RAW" "$R1/sub/C.mzML" "$R1/D.mzml"
INSTRUMENT=auto
list=$(get_valid_files 2>"$T/err" | sed "s|$T/||" | sort | tr '\n' ' ')
check "auto: oldest file decides"      raw-mzml "$(cat "$INSTRUMENT_FILE")"
check "auto: other family dropped"     "raw1/B.RAW raw1/D.mzml raw1/sub/C.mzML " "$list"
grep -q "ignoring 2 raw file" "$T/err" && r=yes || r=no
check "dropped files are reported"     yes "$r"
get_valid_files >/dev/null 2>"$T/err"
check "reported only once"             "" "$(cat "$T/err")"

rm -f "$INSTRUMENT_FILE"
INSTRUMENT=bruker
list=$(get_valid_files 2>/dev/null | sed "s|$T/||" | sort | tr '\n' ' ')
check "bruker: staged names for duplicate .d" \
      "out/.autodiann_state/staged/raw1__A.d out/.autodiann_state/staged/raw2__A.d " "$list"
check "bruker recorded" bruker "$(cat "$INSTRUMENT_FILE")"

# --- staging a .d folder ---------------------------------------------------
get_valid_files > "$T/list" 2>/dev/null
stage_in "$T/list"
s1="$STAGE_DIR/raw1__A.d"
check "staged .d copied"         "$(copy_sig "$R1/A.d")" "$(copy_sig "$s1")"
cmp -s "$R1/A.d/analysis.tdf_bin" "$s1/analysis.tdf_bin" && r=yes || r=no
check "staged .d content"        yes "$r"
ino=$(stat -c %i "$s1/analysis.tdf_bin")   # a second stage_in keeps an up-to-date copy...
stage_in "$T/list"
check "up-to-date copy kept"     "$ino" "$(stat -c %i "$s1/analysis.tdf_bin")"
echo more >> "$R1/A.d/analysis.tdf_bin"    # ...and replaces a stale one
stage_in "$T/list"
check "stale copy replaced"      "$(copy_sig "$R1/A.d")" "$(copy_sig "$s1")"
stage_out "$T/list"
check "stage_out removes copies" "" "$(ls -A "$STAGE_DIR")"
stage_in "$T/list"; mkdir -p "$STAGE_DIR/x.d.partial"
clear_staged_copies
check "clear_staged_copies"      "" "$(ls -A "$STAGE_DIR")"

# --- unsafe names ------------------------------------------------------------
# A name with spaces or shell characters is staged under a safe name; one that
# would then equal another file's basename gets the hashed form.
R3="$T/raw3"; mkdir -p "$R3"
echo raw > "$R3/E (1).raw"; echo raw > "$R3/F_1_.raw"; echo raw > "$R3/F(1).raw"; echo raw > "$R3/G.raw"
RAW_DIRS=("$R3"); rm -f "$INSTRUMENT_FILE" "$STAGE_MAP"; INSTRUMENT=thermo
list=$(get_valid_files 2>"$T/err" | sed "s|$T/||" | sed 's|-[0-9a-f]\{8\}__|-HASH__|' | sort | tr '\n' ' ')
check "unsafe names staged" \
      "out/.autodiann_state/staged/E__1_.raw out/.autodiann_state/staged/raw3-HASH__F_1_.raw raw3/F_1_.raw raw3/G.raw " "$list"
check "staged map source" "$R3/E (1).raw" "$(source_of "$STAGE_DIR/E__1_.raw")"
grep -q "2 have a path with spaces" "$T/err" && r=yes || r=no
check "unsafe names reported" yes "$r"
get_valid_files > "$T/list" 2>/dev/null
stage_in "$T/list"
check "unsafe name copied" raw "$(cat "$STAGE_DIR/E__1_.raw")"
stage_out "$T/list"

# --- OUT_DIR inside RAW_DIR ----------------------------------------------------
# Staged copies under the state directory are not raw files of their own (the
# scan would list them unmapped, and the source under the hashed name).
R4="$T/raw4"; mkdir -p "$R4"
echo raw > "$R4/E (1).raw"; echo raw > "$R4/G.raw"
OUT_DIR="$R4/res/out"; STATE_DIR="$OUT_DIR/.autodiann_state"; mkdir -p "$STATE_DIR"
STAGE_DIR="$STATE_DIR/staged"; STAGE_MAP="$STATE_DIR/staged_map.tsv"; INSTRUMENT_FILE="$STATE_DIR/instrument"
RAW_DIRS=("$R4")
get_valid_files > "$T/list" 2>/dev/null
stage_in "$T/list"
list=$(get_valid_files 2>/dev/null | sed "s|$T/||" | sort | tr '\n' ' ')
check "staged copies in OUT_DIR not scanned" \
      "raw4/G.raw raw4/res/out/.autodiann_state/staged/E__1_.raw " "$list"
check "staged copy in OUT_DIR mapped" "$R4/E (1).raw" "$(source_of "$STAGE_DIR/E__1_.raw")"
stage_out "$T/list"

echo
if [[ $fails -eq 0 ]]; then echo "all checks passed"; else echo "$fails check(s) failed"; exit 1; fi
