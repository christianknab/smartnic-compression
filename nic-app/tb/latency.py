#!/usr/bin/env python3
"""Per-frame latency of the ZFP codecs from `run.sh --latency` (tb_zfp +lat).

    nic-app/tb/latency.py nic-app/tb/build/w29 [--clock-mhz 250] [--csv out.csv]

Reads DIR/lat.txt (cycle timestamps of each frame's first/last beat into and
out of zfp_tx_codec and zfp_rx_codec, with no stalls and one frame in flight)
and DIR/expected.json (frame names, compressed or not).

    head  = first beat out - first beat in   delay the codec puts in front of the frame
    tail  = last beat out  - last beat in    when the frame is done, after its input is

An unmodified Corundum has neither codec, so for a compressed frame head and
tail are the time compression adds on each side. Passthrough frames show what
the codecs cost traffic that isn't compressed. On RX the tail includes writing
out the decompressed data (more beats out than in), which a real link would
mostly overlap with receiving the compressed frame.
"""

import argparse
import csv
import json
import statistics
from pathlib import Path

COLS = ("f in_len tx_in0 tx_in1 tx_out0 tx_out1 tx_out_len "
        "rx_in_len rx_in0 rx_in1 rx_out0 rx_out1 rx_out_len").split()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dir", type=Path)
    ap.add_argument("--clock-mhz", type=float, default=250.0)
    ap.add_argument("--csv", type=Path, help="default DIR/latency.csv")
    args = ap.parse_args()
    ns = 1000.0 / args.clock_mhz

    exp = json.loads((args.dir / "expected.json").read_text())
    w = exp["block_bits"]
    rows = []
    for line in (args.dir / "lat.txt").read_text().split("\n"):
        if not line.strip():
            continue
        r = dict(zip(COLS, map(int, line.split())))
        e = exp["frames"][r["f"]]
        r["name"] = e["name"]
        r["compressed"] = e["compressed"]
        r["tx_head"] = r["tx_out0"] - r["tx_in0"]
        r["tx_tail"] = r["tx_out1"] - r["tx_in1"]
        r["rx_head"] = r["rx_out0"] - r["rx_in0"]
        r["rx_tail"] = r["rx_out1"] - r["rx_in1"]
        r["in_beats"] = (r["in_len"] + 7) // 8
        r["wire_beats"] = (r["rx_in_len"] + 7) // 8
        rows.append(r)

    out = args.csv or args.dir / "latency.csv"
    keys = ["name", "compressed", "in_len", "tx_out_len", "rx_out_len", "in_beats", "wire_beats",
            "tx_head", "tx_tail", "rx_head", "rx_tail"]
    with out.open("w", newline="") as f:
        cw = csv.DictWriter(f, fieldnames=["w"] + keys)
        cw.writeheader()
        for r in rows:
            cw.writerow({"w": w, **{k: r[k] for k in keys}})

    print(f"\nLatency, W={w}, clock {args.clock_mhz:g} MHz ({ns:g} ns/cycle), in cycles [ns]:")
    hdr = f"  {'frame':<26} {'in B':>5} {'wire B':>6}  {'TX head':>9} {'TX tail':>9}  {'RX head':>9} {'RX tail':>9}"
    comp = sorted((r for r in rows if r["compressed"]), key=lambda r: r["in_len"])
    for r in comp:
        if r is comp[0]:
            print("compressed frames:\n" + hdr)
        print(f"  {r['name']:<26} {r['in_len']:>5} {r['tx_out_len']:>6}  "
              + "  ".join(f"{r[k]:>4} [{r[k] * ns:>4.0f}]".rjust(9) for k in ("tx_head", "tx_tail"))
              + "  "
              + "  ".join(f"{r[k]:>4} [{r[k] * ns:>4.0f}]".rjust(9) for k in ("rx_head", "rx_tail")))

    def stats(group: list[dict], label: str) -> None:
        if not group:
            return
        parts = []
        for k in ("tx_head", "tx_tail", "rx_head", "rx_tail"):
            v = [r[k] for r in group]
            parts.append(f"{k} {min(v)}-{max(v)} (median {statistics.median(v):g})")
        print(f"{label} ({len(group)} frames), cycles: " + ", ".join(parts))

    print()
    stats(comp, "compressed")
    stats([r for r in rows if not r["compressed"]], "passthrough")
    full = [r for r in comp if r["in_len"] == max(c["in_len"] for c in comp)]
    if full:
        r = full[0]
        print(f"full-size frame ({r['in_len']} B -> {r['tx_out_len']} B): "
              f"TX adds {r['tx_head']} cycles ({r['tx_head'] * ns:.0f} ns) before the first byte, "
              f"RX adds {r['rx_head']} cycles ({r['rx_head'] * ns:.0f} ns); "
              f"one way head total {(r['tx_head'] + r['rx_head']) * ns:.0f} ns")
    print(f"-> {out}")


if __name__ == "__main__":
    main()
