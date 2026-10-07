#!/bin/bash
# multiplex_args.sh — DIA-NN multiplexing (SILAC / plexDIA) flags
# Sourced by the DIA-NN step scripts after $AUTODIANN_ENV_FILE; not run directly.
#
# multiplex_args <library>: fill the array MPLEX_ARGS with the multiplexing
# flags for a DIA-NN search against <library>. Empty when MULTIPLEX != true.
# An array is used because the --channels value contains spaces and
# semicolons, and must reach DIA-NN as a single argument. Expand it with
#   ${MPLEX_ARGS[@]+"${MPLEX_ARGS[@]}"}
# (the "+" form is safe for an empty array under set -u on Bash 4.2).
#
# Follows the DIA-NN multiplexing guide: the label is declared as a zero-mass
# fixed mod (so the library itself stays label-free), the channels give the
# per-site mass shifts, and --lib-fixed-mod applies the label to the library
# in silico. That last flag is only valid for a label-free library (the
# predicted one); an empirical library generated from multiplexed data already
# carries the label, and DIA-NN requires --lib-fixed-mod to be omitted for it.

multiplex_args() {
    local lib="$1"
    local -a extra=()
    MPLEX_ARGS=()
    [[ "${MULTIPLEX:-false}" == "true" ]] || return 0

    MPLEX_ARGS=(
        --fixed-mod "$MULTIPLEX_LABEL,0.0,$MULTIPLEX_SITES,label"
        --channels "$MULTIPLEX_CHANNELS_SPEC"
        --original-mods
        "--$MULTIPLEX_NORM"
    )
    if [[ "$lib" == "$INSILICO_LIB_DIR/library-predict.predicted.speclib" ]]; then
        MPLEX_ARGS+=(--lib-fixed-mod "$MULTIPLEX_LABEL")
    fi
    if [[ -n "${MULTIPLEX_DECOY_CHANNEL:-}" ]]; then
        MPLEX_ARGS+=(--decoy-channel "$MULTIPLEX_DECOY_CHANNEL")
    fi
    read -ra extra <<<"${MULTIPLEX_EXTRA_FLAGS:-}"
    MPLEX_ARGS+=(${extra[@]+"${extra[@]}"})
    return 0
}
