#!/usr/bin/env python3
"""Run a batch of synchronized zfp_bench simulations in parallel and end each
one once both hosts have printed their results.

    source env.sh
    scripts/run_sync.py pp:raw:1472 pp:nic:1472 stream:cpu:1472 ...
    scripts/run_sync.py --dry-run ...          # show what would run

Each config is BENCH:MODE:PKT[:W] (BENCH pp|pingpong|stream, W default 29).
COUNT comes from --pp-count / --stream-count.

Why this exists: in a synchronized run the simulators advance in lockstep, so
when the first host powers off, the rest can't advance any more and
simbricks-run never returns or writes out.json. The results are already in the
log by then, so this script watches each run's log (logs/sync-<name>.log).
Once both ZBENCH lines are there, it kills the run's process group and writes
output/out.json from the log, in the format scripts/collect.py reads.

All nic configs in a batch must match the W the NIC is built with
(zfp_bench.py refuses otherwise); never rebuild while a batch is running.
"""

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
GUEST_TIME = re.compile(r"\[\s*(\d+\.\d+)\]")


def parse(cfg: str) -> dict:
    parts = cfg.split(":")
    if len(parts) not in (3, 4):
        raise SystemExit(f"bad config {cfg!r}: want BENCH:MODE:PKT[:W]")
    bench = {"pp": "pingpong"}.get(parts[0], parts[0])
    mode, pkt = parts[1], int(parts[2])
    w = int(parts[3]) if len(parts) == 4 else 29
    assert bench in ("stream", "pingpong") and mode in ("raw", "cpu", "nic"), cfg
    return {"bench": bench, "mode": mode, "pkt": pkt, "w": w,
            "name": f"zb-{bench}-{mode}-w{w}-p{pkt}-sync"}


def zbench_lines(log: Path) -> list[str]:
    if not log.exists():
        return []
    return [l[l.find("ZBENCH {"):] for l in log.read_text(errors="replace").splitlines()
            if "ZBENCH {" in l]


def guest_time(log: Path) -> str:
    """Latest guest kernel timestamp in the log: rough simulated-time progress."""
    try:
        with log.open("rb") as f:
            f.seek(max(0, log.stat().st_size - 20000))
            tail = f.read().decode(errors="replace")
    except OSError:
        return "-"
    m = GUEST_TIME.findall(tail)
    return f"{m[-1]}s" if m else "-"


def write_out_json(run_dir: Path, lines: list[str]) -> None:
    out = run_dir / "output" / "out.json"
    if out.exists():
        return
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({
        "_success": True,
        "_from_log": "written by scripts/run_sync.py (sync run killed after results)",
        "log": {"output": [{"merged_output": lines}]},
    }, indent=1))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("configs", nargs="+")
    ap.add_argument("--pp-count", type=int, default=1000)
    ap.add_argument("--stream-count", type=int, default=2000)
    ap.add_argument("--data", default="zfp_compress_decompress/32_2048.bin")
    ap.add_argument("--poll", type=float, default=60, help="seconds between checks")
    ap.add_argument("--timeout-h", type=float, default=12, help="give up on a run after this")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="start even if sims are already running")
    args = ap.parse_args()

    runs = [parse(c) for c in args.configs]
    names = [r["name"] for r in runs]
    if len(set(names)) != len(names):
        raise SystemExit("duplicate configs")

    left = subprocess.run(["pgrep", "-f", "simb_|qemu-system"], capture_output=True, text=True).stdout
    if left.strip() and not args.force:
        raise SystemExit("simulators are already running (pgrep -af 'simb_|qemu-system');\n"
                         "kill them first (pkill -9 -f 'simb_|qemu-system|simbricks-run') or pass --force")

    (REPO / "logs").mkdir(exist_ok=True)
    for r in runs:
        count = args.stream_count if r["bench"] == "stream" else args.pp_count
        r["env"] = {"SIMB_SYNC": "1", "BENCH": r["bench"], "MODE": r["mode"], "PKT": str(r["pkt"]),
                    "ZFP_W": str(r["w"]), "COUNT": str(count), "DATA": args.data}
        r["log"] = REPO / "logs" / f"sync-{r['name']}.log"
        env_s = " ".join(f"{k}={v}" for k, v in r["env"].items())
        print(f"{r['name']}: {env_s} -> {r['log'].relative_to(REPO)}")
    if args.dry_run:
        return

    for r in runs:
        exp_dir = REPO / "out" / r["name"]
        r["existing"] = {p.name for p in exp_dir.iterdir()} if exp_dir.exists() else set()
        r["proc"] = subprocess.Popen(
            ["simbricks-run", "--verbose", "experiments/zfp_bench.py"],
            cwd=REPO, env={**os.environ, **r["env"]},
            stdout=r["log"].open("w"), stderr=subprocess.STDOUT,
            start_new_session=True)  # own process group: killed together
        r["start"] = time.time()
        r["state"] = "running"
        time.sleep(2)  # simbricks-run startup is happier staggered

    def stop(r: dict) -> None:
        try:
            os.killpg(r["proc"].pid, signal.SIGKILL)  # sync QEMU ignores SIGTERM
        except ProcessLookupError:
            pass
        r["proc"].wait()

    try:
        while any(r["state"] == "running" for r in runs):
            time.sleep(args.poll)
            print(time.strftime("%H:%M:%S"))
            for r in runs:
                if r["state"] != "running":
                    continue
                lines = zbench_lines(r["log"])
                elapsed_h = (time.time() - r["start"]) / 3600
                done = r["proc"].poll() is not None
                if len(lines) >= 2 or done or elapsed_h > args.timeout_h:
                    if len(lines) >= 2 and not done:
                        time.sleep(5)  # let the log flush
                        lines = zbench_lines(r["log"])
                    stop(r)
                    exp_dir = REPO / "out" / r["name"]
                    new = sorted((p for p in exp_dir.iterdir() if p.name not in r["existing"]),
                                 key=lambda p: p.stat().st_mtime) if exp_dir.exists() else []
                    if len(lines) >= 2 and new:
                        write_out_json(new[-1], lines)
                        r["state"] = f"done -> {new[-1].relative_to(REPO)}"
                    else:
                        r["state"] = (f"FAILED ({len(lines)} result lines, "
                                      + ("timeout" if elapsed_h > args.timeout_h else "exited")
                                      + f"; see {r['log'].relative_to(REPO)})")
                print(f"  {r['name']:<36} {elapsed_h:5.2f} h  guest {guest_time(r['log']):>12}  "
                      f"results {len(lines)}/2  {r['state']}")
    except KeyboardInterrupt:
        print("interrupted: killing all runs")
        for r in runs:
            if r["state"] == "running":
                stop(r)
        sys.exit(1)

    print("\nall runs finished:")
    for r in runs:
        print(f"  {r['name']}: {r['state']}")
    print("\nnext: scripts/collect.py out/*-sync -o results/sync.csv")


if __name__ == "__main__":
    main()
