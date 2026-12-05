#!/usr/bin/env bash
#
# Simulates zfp_tx_codec -> Corundum's mqnic_egress -> zfp_rx_codec with
# Verilator and checks every frame against the Python model.
#
#   nic-app/tb/run.sh                 # all configurations
#   nic-app/tb/run.sh 29              # one block size
#   nic-app/tb/run.sh --skip-payload  # don't compare the compressed/decoded
#                                     # payloads (works with a size too)
#   nic-app/tb/run.sh --latency [W]   # codec latency per frame, no stalls
#                                     # (lat.txt, summarized by latency.py)
#
# Configurations: BLOCK_BITS 21/29/45.
# Output in nic-app/tb/build/w<W>/ (got.txt, expected.json, sim.log).
set -euo pipefail

TB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$TB_DIR/../.." && pwd)"
# not $BUILD: activating the conda env overwrites that
TB_BUILD="${TB_BUILD:-$TB_DIR/build}"

if ! command -v verilator >/dev/null; then
    set +u
    # shellcheck disable=SC1091
    source "$REPO/env.sh"
    set -u
fi

FPGA="$REPO/component-corundum/corundum/fpga"
SRC_FLAGS=()
for s in "$REPO/nic-app/rtl" "$FPGA/common/rtl" "$FPGA/lib/axis/rtl"; do
    SRC_FLAGS+=(-y "$s" "+incdir+$s")
done

check_flags=()
sim_flags=()
latency=0
while [ $# -gt 0 ]; do
    case "$1" in
        --skip-payload) check_flags=(--skip-payload) ;;
        # no random gaps/stalls, one frame at a time; per-frame codec latency
        # -> build/w<W>/lat.txt, summarized by latency.py
        --latency) latency=1; sim_flags=(+lat) ;;
        *) break ;;
    esac
    shift
done

block_bits=("${1:-21 29 45}")

fails=0
for w in ${block_bits[*]}; do
    d="$TB_BUILD/w${w}"
    rm -rf "$d"
    mkdir -p "$d"

    python3 "$TB_DIR/zfp_vectors.py" gen "$d" --block-bits "$w" --seed "$((w * 100))"

    verilator --binary --timing -j 0 -Wno-fatal -Wno-lint -Wno-style \
        --top-module tb_zfp --Mdir "$d/obj" -o Vtb_zfp \
        +define+ZFP_BLOCK_BITS="$w" \
        "${SRC_FLAGS[@]}" \
        "$TB_DIR/tb_zfp.sv" > "$d/build.log" 2>&1 ||
        { cat "$d/build.log"; exit 1; }

    if ! (cd "$d" && ./obj/Vtb_zfp +seed=$((w * 7)) "${sim_flags[@]}" > sim.log 2>&1); then
        cat "$d/sim.log"
        fails=$((fails + 1))
        continue
    fi
    grep -E "ERROR|tb_zfp:" "$d/sim.log" || true
    python3 "$TB_DIR/zfp_vectors.py" check "$d" "${check_flags[@]}" || fails=$((fails + 1))
    if [ "$latency" = 1 ]; then
        python3 "$TB_DIR/latency.py" "$d"
    fi
done

if [ "$fails" -ne 0 ]; then
    echo "$fails configuration(s) FAILED"
    exit 1
fi
echo "all configurations passed"
