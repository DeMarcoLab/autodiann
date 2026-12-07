#!/bin/bash
# diann_cfg.sh — per-step DIA-NN option file (modifications, multiplexing,
# Synchro-PASEF)
# Sourced by the DIA-NN step scripts after $AUTODIANN_ENV_FILE; not run directly.
#
# diann_cfg <step> [library]: write MOD_FLAGS, plus the multiplexing (SILAC /
# plexDIA) flags when MULTIPLEX=true and --quant-tims-sum for Synchro-PASEF
# timsTOF data (search steps only), to $OUT_DIR/.autodiann_state/diann-<step>.cfg
# and set the array DIANN_CFG_ARGS to (--cfg <file>); empty if there is nothing
# to write. Pass it where MOD_FLAGS would go (DIA-NN applies options in order):
#   ${DIANN_CFG_ARGS[@]+"${DIANN_CFG_ARGS[@]}"}
# (the "+" form is safe for an empty array under set -u on Bash 4.2).
#
# These options go through --cfg rather than the command line because the
# cluster's diann-linux is a wrapper that re-parses its arguments through a
# shell. There, the ';' in a --channels value ends the DIA-NN command (the rest
# was run as separate commands, leaving one channel and a non-zero exit), and
# the '*n' in an N-terminal --var-mod is a glob that matches any filename
# ending in 'n' in the working directory. DIA-NN reads the --cfg file itself.
#
# Multiplexing follows the DIA-NN guide: the label is declared as a zero-mass
# fixed mod (so the library itself stays label-free), the channels give the
# per-site mass shifts, and --lib-fixed-mod applies the label to the library
# in silico. That last flag is only valid for a label-free library (the
# predicted one); an empirical library generated from multiplexed data already
# carries the label, and DIA-NN requires --lib-fixed-mod to be omitted for it.
# Library generation (no library argument) gets no multiplexing flags, so the
# predicted library stays label-free.

# Print the options in string $1 one per line, breaking before each "--".
_cfg_lines() {
    local tok line=""
    local -a toks=()
    read -ra toks <<<"$1"
    for tok in ${toks[@]+"${toks[@]}"}; do
        if [[ "$tok" == --* && -n "$line" ]]; then
            echo "$line"
            line=""
        fi
        line="${line:+$line }$tok"
    done
    if [[ -n "$line" ]]; then
        echo "$line"
    fi
}

diann_cfg() {
    local step="$1" lib="${2:-}" cfg
    DIANN_CFG_ARGS=()
    cfg="$OUT_DIR/.autodiann_state/diann-$step.cfg"
    mkdir -p "$(dirname "$cfg")"

    {
        _cfg_lines "${MOD_FLAGS:-}"
        if [[ "${MULTIPLEX:-false}" == "true" && -n "$lib" ]]; then
            echo "--fixed-mod $MULTIPLEX_LABEL,0.0,$MULTIPLEX_SITES,label"
            echo "--channels $MULTIPLEX_CHANNELS_SPEC"
            echo "--original-mods"
            echo "--$MULTIPLEX_NORM"
            if [[ "$lib" == "$INSILICO_LIB_DIR/library-predict.predicted.speclib" ]]; then
                echo "--lib-fixed-mod $MULTIPLEX_LABEL"
            fi
            if [[ -n "${MULTIPLEX_DECOY_CHANNEL:-}" ]]; then
                echo "--decoy-channel $MULTIPLEX_DECOY_CHANNEL"
            fi
            _cfg_lines "${MULTIPLEX_EXTRA_FLAGS:-}"
        fi
        # Synchro-PASEF (Bruker timsTOF): DIA-NN asks for --quant-tims-sum.
        if [[ "${SYNCHRO_PASEF:-false}" == "true" && -n "$lib" \
              && "$(cat "$OUT_DIR/.autodiann_state/instrument" 2>/dev/null)" == "bruker" ]]; then
            echo "--quant-tims-sum"
        fi
    } > "$cfg"

    if [[ -s "$cfg" ]]; then
        DIANN_CFG_ARGS=(--cfg "$cfg")
    fi
    return 0
}
