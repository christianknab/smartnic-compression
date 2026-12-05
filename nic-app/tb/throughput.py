#!/usr/bin/env python3
"""Codec throughput from `run.sh --throughput` (tb_zfp +tput).

    nic-app/tb/throughput.py build/w29/tput-* [--clock-mhz 250] [--csv out.csv]

Each DIR (tput-p<PL>-<kind>) holds one back-to-back run of N same-size
frames with no stalls. kind: comp = compressed by the codecs, pass = not
marked, so the codecs pass them through, none = baseline with both codecs
wired out (plain Corundum, ZFP_TB_BYPASS). The RX codec gets its input only
once every frame is on the wire, so each codec is measured on its own. From
DIR/lat.txt (per-frame cycle timestamps), DIR/expected.json and DIR/sim.log:

    TX cycles/frame  spacing of frame starts into zfp_tx_codec (how fast it accepts frames)
    RX cycles/frame  spacing of frame starts out of zfp_rx_codec (how fast it delivers them)
    no codec         cycles the frame takes at one 8-byte beat per cycle (no gaps)

    Gb/s = bits of the *uncompressed* frame (or its UDP payload) per frame time.
    The datapath limit is DATA_WIDTH x clock = 64 bit x 250 MHz = 16 Gb/s.

"TX held off" counts cycles where mqnic_egress (Corundum's TX checksum, after
the codec) wasn't ready for the codec's output: when it is nonzero, part of the
TX rate is that block's limit, not the codec's.
"""

import argparse
import csv
import json
import re
from pathlib import Path

COLS = ("f in_len tx_in0 tx_in1 tx_out0 tx_out1 tx_out_len "
        "rx_in_len rx_in0 rx_in1 rx_out0 rx_out1 rx_out_len").split()
HDR = 42  # Ethernet + IPv4 + UDP


def one(d: Path, ns: float) -> dict:
    exp = json.loads((d / "expected.json").read_text())
    frames = exp["frames"]
    rows = [dict(zip(COLS, map(int, l.split())))
            for l in (d / "lat.txt").read_text().splitlines() if l.strip()]
    n = len(rows)
    if n < 2 or n != len(frames):
        raise SystemExit(f"{d}: {n} frames timed, {len(frames)} expected")
    if len({f["compressed"] for f in frames}) != 1:
        raise SystemExit(f"{d}: mixed compressed/passthrough frames")
    in_len = rows[0]["in_len"]
    wire_len = len(frames[0]["wire"]) // 2
    pl = in_len - HDR
    m = re.search(r"tput: tx backpressure (\d+) cycles", (d / "sim.log").read_text())
    tx_cyc = (rows[-1]["tx_in0"] - rows[0]["tx_in0"]) / (n - 1)
    rx_cyc = (rows[-1]["rx_out0"] - rows[0]["rx_out0"]) / (n - 1)
    beats = (in_len + 7) // 8
    gbps = lambda nbytes, cyc: nbytes * 8 / (cyc * ns)
    return {
        "w": exp["block_bits"], "payload": pl, "kind": d.name.rsplit("-", 1)[-1],
        "frames": n, "frame_bytes": in_len, "wire_bytes": wire_len, "no_codec_cycles": beats,
        "tx_cycles": tx_cyc, "rx_cycles": rx_cyc,
        "tx_frame_gbps": gbps(in_len, tx_cyc), "tx_payload_gbps": gbps(pl, tx_cyc),
        "tx_wire_gbps": gbps(wire_len, tx_cyc),
        "rx_frame_gbps": gbps(in_len, rx_cyc), "rx_payload_gbps": gbps(pl, rx_cyc),
        "no_codec_frame_gbps": gbps(in_len, beats),
        "tx_efficiency": beats / tx_cyc, "rx_efficiency": beats / rx_cyc,
        "tx_held_off_cycles": int(m.group(1)) if m else -1,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dirs", nargs="+", type=Path)
    ap.add_argument("--clock-mhz", type=float, default=250.0)
    ap.add_argument("--csv", type=Path)
    args = ap.parse_args()
    ns = 1000.0 / args.clock_mhz

    order = {"none": 0, "comp": 1, "pass": 2}
    res = sorted((one(d, ns) for d in args.dirs),
                 key=lambda r: (r["payload"], order.get(r["kind"], 9)))
    base = {r["payload"]: r for r in res if r["kind"] == "none"}
    for r in res:  # cost vs plain Corundum, per side
        b = base.get(r["payload"])
        r["tx_extra_cycles"] = r["tx_cycles"] - b["tx_cycles"] if b else None
        r["rx_extra_cycles"] = r["rx_cycles"] - b["rx_cycles"] if b else None
    if args.csv:
        with args.csv.open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(res[0]))
            w.writeheader()
            w.writerows(res)

    print(f"\nThroughput, W={res[0]['w']}, back to back, {args.clock_mhz:g} MHz "
          f"(datapath limit {64 * args.clock_mhz / 1000:g} Gb/s). Gb/s of uncompressed data:")
    print(f"  {'payload':>7} {'kind':<5} {'frame B':>7} {'wire B':>6} | {'cycles/frame':^22} | "
          f"{'frame Gb/s':^20} | {'payload Gb/s':^13} | {'held':>4} | {'vs none':^9}")
    print(f"  {'':>7} {'':<5} {'':>7} {'':>6} | {'no codec':>8} {'TX':>6} {'RX':>6} | "
          f"{'no codec':>8} {'TX':>5} {'RX':>5} | {'TX':>6} {'RX':>6} | {'off':>4} | {'TX':>4} {'RX':>4}")
    for r in res:
        print(f"  {r['payload']:>7} {r['kind']:<5} {r['frame_bytes']:>7} {r['wire_bytes']:>6} | "
              f"{r['no_codec_cycles']:>8} {r['tx_cycles']:>6.1f} {r['rx_cycles']:>6.1f} | "
              f"{r['no_codec_frame_gbps']:>8.2f} {r['tx_frame_gbps']:>5.2f} {r['rx_frame_gbps']:>5.2f} | "
              f"{r['tx_payload_gbps']:>6.2f} {r['rx_payload_gbps']:>6.2f} | {r['tx_held_off_cycles']:>4} | "
              + " ".join(f"{r[k]:>+4.0f}" if r[k] is not None else f"{'-':>4}"
                         for k in ("tx_extra_cycles", "rx_extra_cycles")))
    print("  vs none: extra cycles per frame compared with plain Corundum (codecs wired out)")
    if args.csv:
        print(f"-> {args.csv}")


if __name__ == "__main__":
    main()
