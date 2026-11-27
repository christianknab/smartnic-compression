#!/usr/bin/env python3
"""Checks the C codec (scripts/guest/zfp_sw.c, via zbench) bit for bit against
the Python model of the RTL (nic-app/tb/zfp_vectors.py).

    scripts/test_zfp_sw.py [--zbench PATH] [--payloads N]

Builds zbench on the host if no path is given. Exit status 1 on any mismatch.
"""

import argparse
import random
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "nic-app" / "tb"))
from zfp_vectors import (CODEC_HDR_BYTES, VERSION, c_bytes, decode_block,  # noqa: E402
                         encode_block, float_payload, n_blocks)


def build(out: Path) -> Path:
    g = REPO / "scripts" / "guest"
    subprocess.run(["gcc", "-O2", "-Wall", "-o", str(out), str(g / "zbench.c"),
                    str(g / "zfp_sw.c"), "-lm"], check=True)
    return out


def model_compress(payload: bytes, w: int) -> bytes:
    pl_len = len(payload)
    padded = payload + b"\0" * (n_blocks(pl_len) * 16 - pl_len)
    bits = 0
    for b in range(n_blocks(pl_len)):
        bits |= encode_block(list(struct.unpack_from("<4I", padded, b * 16)), w) << (b * w)
    hdr = pl_len.to_bytes(2, "big") + bytes([w, VERSION, 0, 0])
    assert len(hdr) == CODEC_HDR_BYTES
    return hdr + bits.to_bytes(c_bytes(pl_len, w), "little")


def model_decompress(comp: bytes, w: int) -> bytes:
    orig = int.from_bytes(comp[:2], "big")
    bits = int.from_bytes(comp[CODEC_HDR_BYTES:], "little")
    out = b"".join(struct.pack("<4I", *decode_block((bits >> (b * w)) & ((1 << w) - 1), w))
                   for b in range(n_blocks(orig)))
    return out[:orig]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--zbench", type=Path)
    ap.add_argument("--payloads", type=int, default=40)
    args = ap.parse_args()

    rng = random.Random(1234)
    fails = 0
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        zb = args.zbench or build(td / "zbench")
        sizes = [4, 5, 7, 8, 13, 100, 368] + [rng.randrange(4, 2000) for _ in range(args.payloads)]
        cases = 0
        for w in (21, 29, 45):
            for i, nf in enumerate(sizes):
                payload = float_payload(rng, nf)
                if i % 7 == 0:  # specials: zeros, signed zeros, inf/nan, denormals, extremes
                    specials = [0x00000000, 0x80000000, 0x7F800000, 0xFF800000, 0x7FC00000,
                                0x00000001, 0x007FFFFF, 0x7F7FFFFF, 0x3F800000]
                    payload = struct.pack(f"<{nf}I", *(rng.choice(specials) for _ in range(nf)))
                fin, fc, fd = td / "in.bin", td / "c.bin", td / "d.bin"
                fin.write_bytes(payload)
                subprocess.run([str(zb), "compress", str(w), str(fin), str(fc)], check=True)
                subprocess.run([str(zb), "decompress", str(fc), str(fd)], check=True)
                want_c = model_compress(payload, w)
                want_d = model_decompress(want_c, w)
                got_c, got_d = fc.read_bytes(), fd.read_bytes()
                cases += 1
                if got_c != want_c:
                    fails += 1
                    bad = next((j for j in range(min(len(got_c), len(want_c)))
                                if got_c[j] != want_c[j]), min(len(got_c), len(want_c)))
                    print(f"FAIL compress W={w} {4 * nf} B: first diff at byte {bad}")
                elif got_d != want_d:
                    fails += 1
                    print(f"FAIL decompress W={w} {4 * nf} B")
    print(f"{'PASS' if not fails else 'FAIL'}: {cases - fails}/{cases} payloads bit-exact")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
