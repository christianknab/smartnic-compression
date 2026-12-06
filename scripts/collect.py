#!/usr/bin/env python3
"""Collect zbench results from simbricks runs into one CSV.

    scripts/collect.py                       # out/zb-*/*/ -> results.csv
    scripts/collect.py out/zb-stream-nic-* -o nic.csv --link-gbps 16

One row per run: the ZBENCH lines of both hosts (prefixed send_/recv_ or
pp_/echo_), the bytes on the wire from switch.pcap, and derived metrics:

    wire_ratio        original payload bytes / UDP payload bytes on the wire
    wire_frame_bytes  Ethernet frames incl. FCS, preamble and inter-frame gap
    link_util         wire bits / (link rate x receiver elapsed time)
    *_cpu_util        (user + sys CPU time) / elapsed time, per host
    *_cpu_s_per_gb    CPU seconds per GB of original payload, per host

The pcap counts data traffic only (UDP port 5555; the control port is left
out). Its timestamps aren't used: durations come from the guests' clocks.
"""

import argparse
import csv
import json
import struct
from pathlib import Path

DATA_PORT = 5555
ETH_OVERHEAD = 4 + 8 + 12  # FCS, preamble + SFD, inter-frame gap
MIN_FRAME = 60             # without FCS
ROLE_PREFIX = {"send": "send_", "recv": "recv_", "pingpong": "pp_", "echo": "echo_"}


def pcap_data_bytes(path: Path) -> dict:
    """Frames, frame bytes on the wire and UDP payload bytes for UDP port DATA_PORT."""
    res = {"wire_frames": 0, "wire_frame_bytes": 0, "wire_udp_payload_bytes": 0}
    if not path.exists():
        return res
    b = path.read_bytes()
    if len(b) < 24:
        return res
    magic = struct.unpack_from("<I", b, 0)[0]
    endian = "<" if magic in (0xA1B2C3D4, 0xA1B23C4D) else ">"
    off = 24
    while off + 16 <= len(b):
        _, _, incl, orig = struct.unpack_from(endian + "IIII", b, off)
        f = b[off + 16:off + 16 + incl]
        off += 16 + incl
        if len(f) < 42 or f[12:14] != b"\x08\x00" or f[23] != 17:
            continue
        ihl = (f[14] & 0xF) * 4
        u = 14 + ihl
        sport, dport, ulen = struct.unpack_from(">HHH", f, u)
        if DATA_PORT not in (sport, dport):
            continue
        res["wire_frames"] += 1
        res["wire_frame_bytes"] += max(orig, MIN_FRAME) + ETH_OVERHEAD
        res["wire_udp_payload_bytes"] += ulen - 8
    return res


def zbench_lines(out_json: Path) -> list[dict]:
    data = json.loads(out_json.read_text())
    rows = []
    for name, sim in data.items():
        if name.startswith("_") or not isinstance(sim, dict):
            continue
        for o in sim.get("output", []):
            for line in o.get("merged_output", []):
                i = line.find("ZBENCH {")
                if i >= 0:
                    try:
                        rows.append(json.loads(line[i + 7:].replace(": inf", ": null")))
                    except json.JSONDecodeError:
                        pass
    return rows


def collect_run(run: Path, link_gbps: float) -> dict | None:
    out_json = run / "output" / "out.json"
    if not out_json.exists():
        return None
    row = {"run": str(run), "success": json.loads(out_json.read_text()).get("_success"),
           "sync": run.parent.name.endswith("-sync")}
    for z in zbench_lines(out_json):
        prefix = ROLE_PREFIX.get(z.get("role"), z.get("role", "x") + "_")
        for k in ("mode", "w", "pkt", "data"):
            row.setdefault(k, z.get(k))
        for k, v in z.items():
            if k not in ("role", "mode", "w", "pkt", "data"):
                row[prefix + k] = v
    row.update(pcap_data_bytes(run / "switch.pcap"))

    payload = row.get("send_payload_bytes")
    if payload is None and row.get("recv_sent") is not None:
        # stream run without the sender's line (lost at shutdown in a sync run)
        payload = row["recv_sent"] * row["pkt"]
    if payload is None and row.get("pp_replies") is not None:
        # ping-pong: every answered request crossed the wire twice
        payload = row["pp_replies"] * 2 * row["pkt"]
    if payload and row["wire_udp_payload_bytes"]:
        row["wire_ratio"] = payload / row["wire_udp_payload_bytes"]
    el = row.get("recv_elapsed_s")
    if el:
        row["link_util"] = row["wire_frame_bytes"] * 8 / (link_gbps * 1e9 * el)
    for side in ("send", "recv"):
        el = row.get(f"{side}_elapsed_s")
        cpu = (row.get(f"{side}_cpu_user_s") or 0) + (row.get(f"{side}_cpu_sys_s") or 0)
        if el:
            row[f"{side}_cpu_util"] = cpu / el
        if payload:
            row[f"{side}_cpu_s_per_gb"] = cpu / (payload / 1e9)
    return row


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dirs", nargs="*", type=Path,
                    help="experiment dirs (out/<name>) or run dirs (out/<name>/<n>); "
                         "default out/zb-*")
    ap.add_argument("-o", "--out", type=Path, default=Path("results.csv"))
    ap.add_argument("--link-gbps", type=float, default=16.0,
                    help="line rate for link_util (Corundum MAC: 64 bit x 250 MHz)")
    args = ap.parse_args()

    dirs = args.dirs or sorted(Path("out").glob("zb-*"))
    runs = []
    for d in dirs:
        runs += [d] if (d / "output").exists() else sorted(p for p in d.iterdir() if p.is_dir())
    rows = [r for r in (collect_run(r, args.link_gbps) for r in runs) if r]
    if not rows:
        raise SystemExit("no runs found")

    keys = list(dict.fromkeys(k for r in rows for k in r))
    with args.out.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)

    print(f"{len(rows)} runs -> {args.out}")
    for r in rows:
        print(f"  {Path(r['run']).parent.name}/{Path(r['run']).name}: "
              f"ratio {r.get('wire_ratio', 0):.2f}, "
              f"goodput {r.get('recv_goodput_mbps', 0) or 0:.1f} Mb/s, "
              f"loss {r.get('recv_loss', 0) or 0:.3f}, "
              f"verified {r.get('recv_verified', r.get('pp_verified'))}, "
              f"rtt median {r.get('pp_rtt_median_us', '-')} us")


if __name__ == "__main__":
    main()
