#!/usr/bin/env python3
"""Checks the NIC's ZFP UDP compression end to end (runs in the guests).

    udp_floats.py recv --w W      # on the receiver, prints one line per datagram
    udp_floats.py send <ip>       # on the sender

The sender sends every entry of CASES once. Each case has a unique (port,
length), so the receiver knows which one arrived. For "zfp" cases it expects
the payload after one round trip through the bit-exact model of the NIC's
encoder/decoder (zfp_vectors.py, copied next to this script); for "exact" cases
the payload unchanged (other port, too short, not a whole number of floats, or
not marked with the DSCP -- the NIC must leave those alone).

W (bits per block of 4 floats) must match the ZFP_BLOCK_BITS the NICs were
built with.
"""

import math
import os
import random
import socket
import struct
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from zfp_vectors import decode_block, encode_block  # noqa: E402

PORT = 5555
OTHER_PORT = 5556
DSCP = 13

# (port, payload bytes, DSCP marked, expected result, data kind)
CASES = [
    (PORT, 368 * 4, True, "zfp", "smooth"),     # 1472 B, largest that fits a 1500 B MTU
    (PORT, 362 * 4, True, "zfp", "noise"),      # 1448 B
    (PORT, 4 * 4, True, "zfp", "smooth"),       # 16 B, smallest the NIC compresses
    (PORT, 5 * 4, True, "zfp", "noise"),        # partial last block
    (PORT, 10 * 4, True, "zfp", "smooth"),      # partial block, odd 8-byte word count
    (PORT, 100 * 4, True, "zfp", "noise"),
    (PORT, 3 * 4, True, "exact", "smooth"),     # below the minimum
    (PORT, 100 * 4 + 2, True, "exact", "noise"),  # not a whole number of floats
    (OTHER_PORT, 361 * 4, True, "exact", "noise"),  # not our port
    (PORT, 101 * 4, False, "exact", "smooth"),  # not marked with the DSCP
]


def payload(idx: int) -> bytes:
    _, nbytes, _, _, kind = CASES[idx]
    rng = random.Random(idx)
    nfloats = nbytes // 4
    if kind == "smooth":
        a, ph = rng.uniform(1.0, 100.0), rng.uniform(0, 6.28)
        vals = [a * math.sin(ph + 0.05 * i) for i in range(nfloats)]
    else:
        vals = [rng.uniform(-1000.0, 1000.0) for _ in range(nfloats)]
    data = struct.pack(f"<{nfloats}f", *vals)
    return data + bytes(rng.randrange(256) for _ in range(nbytes - len(data)))


def zfp_roundtrip(data: bytes, w: int) -> bytes:
    """What the receiving host should get: every block of 4 floats (last one
    zero padded) through encode_block/decode_block."""
    padded = data + b"\0" * (-len(data) % 16)
    out = b"".join(
        struct.pack("<4I", *decode_block(
            encode_block(list(struct.unpack_from("<4I", padded, i)), w), w))
        for i in range(0, len(padded), 16))
    return out[:len(data)]


def errors(sent: bytes, got: bytes) -> tuple[float, float]:
    """(max abs err, max rel err) over the floats both have."""
    n = min(len(sent), len(got)) // 4
    a = struct.unpack(f"<{n}f", sent[:n * 4])
    b = struct.unpack(f"<{n}f", got[:n * 4])
    pairs = [(x, y) for x, y in zip(a, b) if math.isfinite(x) and math.isfinite(y)]
    max_abs = max((abs(x - y) for x, y in pairs), default=0.0)
    max_rel = max((abs(x - y) / abs(x) for x, y in pairs if x != 0.0), default=0.0)
    return max_abs, max_rel


def recv(w: int) -> None:
    by_key = {(port, nbytes): i for i, (port, nbytes, *_) in enumerate(CASES)}
    assert len(by_key) == len(CASES), "cases must have unique (port, length)"

    socks = []
    for port in (PORT, OTHER_PORT):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("0.0.0.0", port))
        s.settimeout(0.1)
        socks.append(s)
    print(f"recv: listening, W={w}", flush=True)

    passed = 0
    seen = set()
    deadline = time.time() + 120
    while len(seen) < len(CASES) and time.time() < deadline:
        for s in socks:
            try:
                data, _ = s.recvfrom(65536)
            except socket.timeout:
                continue
            port = s.getsockname()[1]
            idx = by_key.get((port, len(data)))
            if idx is None:
                print(f"recv: port {port}: {len(data)} B, unknown case -> FAIL", flush=True)
                continue
            seen.add(idx)
            kind = CASES[idx][3]
            sent = payload(idx)
            want = zfp_roundtrip(sent, w) if kind == "zfp" else sent
            ok = data == want
            passed += ok
            max_abs, max_rel = errors(sent, data)
            print(f"recv: case {idx} port {port}: {len(data)} B, expect {kind}, "
                  f"max abs err {max_abs:.3e}, max rel err {max_rel:.2e} "
                  f"-> {'PASS' if ok else 'FAIL'}", flush=True)
            if not ok:
                if data == sent:
                    print("recv:   arrived uncompressed (NIC did not touch it)", flush=True)
                else:
                    bad = next(i for i in range(len(data)) if data[i] != want[i])
                    print(f"recv:   first mismatch at byte {bad}: got {data[bad:bad+8].hex()} "
                          f"want {want[bad:bad+8].hex()}", flush=True)
    print(f"recv: RESULT {passed}/{len(CASES)} passed, "
          f"missing cases {sorted(set(range(len(CASES))) - seen)}", flush=True)


def send(ip: str) -> None:
    marked = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    # opt this socket's datagrams in to NIC compression
    marked.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, DSCP << 2)
    plain = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    for idx, (port, nbytes, mark, kind, _) in enumerate(CASES):
        (marked if mark else plain).sendto(payload(idx), (ip, port))
        print(f"send: case {idx} -> port {port}, {nbytes} B, "
              f"{'marked' if mark else 'unmarked'}, expect {kind}", flush=True)
        time.sleep(0.2)


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "recv":
        recv(int(sys.argv[3]) if len(sys.argv) >= 4 and sys.argv[2] == "--w" else 29)
    elif len(sys.argv) >= 3 and sys.argv[1] == "send":
        send(sys.argv[2])
    else:
        sys.exit(__doc__)
