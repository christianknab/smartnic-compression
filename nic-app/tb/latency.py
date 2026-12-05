#!/usr/bin/env python3
"""Per-frame latency of the ZFP codecs from `run.sh --latency` (tb_zfp +lat).

    nic-app/tb/latency.py nic-app/tb/build/w29 [--clock-mhz 250] [--csv out.csv]

Reads DIR/lat.txt (cycle timestamps of each frame's first/last beat into and
out of zfp_tx_codec and zfp_rx_codec, with no stalls and one frame in flight)
and DIR/expected.json (frame names, compressed or not).

    head  = first beat out - first beat in       delay before the frame's first byte
    tail  = last beat out  - last beat in        when the frame is done, after its input is
    total = last beat out  - first beat in + 1   cycles the frame spends in the codec
    added = total - baseline beats               what the codec adds to the whole frame

The baseline is how long the uncompressed frame takes to stream past that point
without a codec (8 bytes per beat, one beat per cycle): its input beats on TX,
its output beats on RX. An unmodified Corundum has neither codec, so for a
compressed frame head and added are what compression costs on each side.
Passthrough frames show what the codecs cost traffic that isn't compressed.

Use added rather than tail on RX: the RX codec throttles its input (it writes
out about 4x more beats than it reads), so the last input beat arrives late and
the tail looks shorter than the time the frame really spends there.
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
        r["out_beats"] = (r["rx_out_len"] + 7) // 8
        r["tx_total"] = r["tx_out1"] - r["tx_in0"] + 1
        r["rx_total"] = r["rx_out1"] - r["rx_in0"] + 1
        r["tx_added"] = r["tx_total"] - r["in_beats"]
        r["rx_added"] = r["rx_total"] - r["out_beats"]
        rows.append(r)

    out = args.csv or args.dir / "latency.csv"
    keys = ["name", "compressed", "in_len", "tx_out_len", "rx_out_len",
            "in_beats", "wire_beats", "out_beats",
            "tx_head", "tx_tail", "tx_total", "tx_added",
            "rx_head", "rx_tail", "rx_total", "rx_added"]
    with out.open("w", newline="") as f:
        cw = csv.DictWriter(f, fieldnames=["w"] + keys)
        cw.writeheader()
        for r in rows:
            cw.writerow({"w": w, **{k: r[k] for k in keys}})

    print(f"\nLatency, W={w}, clock {args.clock_mhz:g} MHz ({ns:g} ns/cycle), in cycles:")
    cols = ("tx_head", "tx_tail", "tx_total", "tx_added", "rx_head", "rx_tail", "rx_total", "rx_added")
    hdr = (f"  {'frame':<26} {'in B':>5} {'wire B':>6} {'beats':>9}  "
           + " ".join(f"{c:>8}" for c in cols))
    comp = sorted((r for r in rows if r["compressed"]), key=lambda r: r["in_len"])
    print("compressed frames (beats = in/wire/out):\n" + hdr)
    for r in comp:
        beats = f"{r['in_beats']}/{r['wire_beats']}/{r['out_beats']}"
        print(f"  {r['name']:<26} {r['in_len']:>5} {r['tx_out_len']:>6} {beats:>9}  "
              + " ".join(f"{r[c]:>8}" for c in cols))

    def stats(group: list[dict], label: str) -> None:
        if not group:
            return
        parts = []
        for k in ("tx_head", "tx_added", "rx_head", "rx_added"):
            v = [r[k] for r in group]
            parts.append(f"{k} {min(v)}-{max(v)} (median {statistics.median(v):g})")
        print(f"{label} ({len(group)} frames), cycles: " + ", ".join(parts))

    print()
    stats(comp, "compressed")
    stats([r for r in rows if not r["compressed"]], "passthrough")
    full = [r for r in comp if r["in_len"] == max(c["in_len"] for c in comp)]
    if full:
        r = full[0]
        print(f"full-size frame ({r['in_len']} B -> {r['tx_out_len']} B on the wire):")
        print(f"  TX: first byte +{r['tx_head']} cycles ({r['tx_head'] * ns:.0f} ns), "
              f"whole frame {r['tx_total']} vs {r['in_beats']} cycles -> "
              f"+{r['tx_added']} ({r['tx_added'] * ns:.0f} ns)")
        print(f"  RX: first byte +{r['rx_head']} cycles ({r['rx_head'] * ns:.0f} ns), "
              f"whole frame {r['rx_total']} vs {r['out_beats']} cycles -> "
              f"+{r['rx_added']} ({r['rx_added'] * ns:.0f} ns)")
        print(f"  one way: first byte +{(r['tx_head'] + r['rx_head']) * ns:.0f} ns, "
              f"whole frame +{(r['tx_added'] + r['rx_added']) * ns:.0f} ns")
    print(f"-> {out}")


if __name__ == "__main__":
    main()
