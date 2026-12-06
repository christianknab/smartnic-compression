"""Benchmark: stream or ping-pong fp32 data host1 -> host0, raw / CPU / NIC compression.

Same topology as corundum_qemu_vp.py. Both hosts run scripts/guest/zbench
(built statically on the host by this script); see the top of zbench.c for
what each mode does. Everything is set with environment variables:

    BENCH     stream (default) | pingpong
    MODE      raw (default) | cpu | nic
    ZFP_W     21 | 29 (default) | 45; for nic mode it must match the NIC build
              (ZFP_BLOCK_BITS=W ./setup.sh corundum); checked below
    PKT       original payload bytes per datagram (default 1472)
    COUNT     datagrams (default 2000 stream, 200 pingpong)
    RATE      offered payload rate in Mbit/s for stream, 0 = as fast as possible
    DATA      fp32 file relative to the repo, or "sine"
              (default zfp_compress_decompress/32_2048.bin)
    SIMB_SYNC 1 = synchronized (timing-accurate, ~3800x slower)

    source env.sh
    MODE=nic simbricks-run --verbose experiments/zfp_bench.py
    scripts/show_output.py -g ZBENCH
    scripts/collect.py                      # all runs -> results.csv

Output: out/zb-<bench>-<mode>-w<W>-p<PKT>-<sync|nosync>/<run>/ (switch.pcap
next to output/).
"""

import os
import re
import subprocess
from pathlib import Path

from simbricks.orchestration import system
from simbricks.orchestration.helpers import simulation as sim_helpers
from simbricks.orchestration.helpers import instantiation as inst_helpers
from simbricks.components.qemu import simulation as qemu_sim
from simbricks.components.net.simulation import base as net_sim
from simbricks.components.corundum import system as corundum_sys
from simbricks.components.corundum import simulation as corundum_sim

SYNC = os.environ.get("SIMB_SYNC", "0") == "1"
BENCH = os.environ.get("BENCH", "stream")
MODE = os.environ.get("MODE", "raw")
W = int(os.environ.get("ZFP_W", "29"))
PKT = int(os.environ.get("PKT", "1472"))
COUNT = int(os.environ.get("COUNT", "2000" if BENCH == "stream" else "200"))
RATE = float(os.environ.get("RATE", "0"))
DATA = os.environ.get("DATA", "zfp_compress_decompress/32_2048.bin")
assert BENCH in ("stream", "pingpong"), BENCH
assert MODE in ("raw", "cpu", "nic"), MODE

_repo = Path(__file__).resolve().parent.parent
img_dir = Path(os.environ.get("SIMB_ROOT", _repo / ".simbricks")) / "images" / "base"
guest_dir = _repo / "scripts" / "guest"
build_dir = _repo / "scripts" / "build"
zbench = build_dir / "zbench"


def build_zbench() -> None:
    """Static binary for the guest; rebuilt when a source is newer."""
    srcs = [guest_dir / f for f in ("zbench.c", "zfp_sw.c", "zfp_sw.h")]
    if zbench.exists() and all(s.stat().st_mtime <= zbench.stat().st_mtime for s in srcs):
        return
    build_dir.mkdir(exist_ok=True)
    subprocess.run(["gcc", "-static", "-O2", "-Wall", "-o", str(zbench),
                    str(srcs[0]), str(srcs[1]), "-lm"], check=True)


def nic_block_bits() -> int:
    """ZFP_BLOCK_BITS simb_corundum was last built with (see setup.sh)."""
    stamp = _repo / "component-corundum" / "corundum" / "obj_dir" / ".app_vflags"
    m = re.search(r"\+define\+ZFP_BLOCK_BITS=(\d+)", stamp.read_text()) if stamp.exists() else None
    return int(m.group(1)) if m else 29


build_zbench()
if MODE == "nic" and nic_block_bits() != W:
    raise SystemExit(f"NIC is built with W={nic_block_bits()}, not ZFP_W={W}: "
                     f"run ZFP_BLOCK_BITS={W} ./setup.sh corundum")

# 1. System Configuration (Hardware & Topology)
syst = system.System("corundum-zbench")

base_disk = system.ExternalDiskImage(
    syst,
    path=str(img_dir / "base"),
    boot_dir=str(img_dir / "boot"),
)

switch = system.EthSwitch(syst)
switch.name = "switch"


def add_host(
    name: str, ip: str
) -> tuple[corundum_sys.CorundumLinuxHost, corundum_sys.CorundumNIC]:
    host = corundum_sys.CorundumLinuxHost(syst)
    host.name = name
    host.add_disk(base_disk)
    host.add_disk(system.LinuxConfigDiskImage(syst, host))
    nic = corundum_sys.CorundumNIC(syst)
    nic.name = f"{name}-nic"
    nic.add_ipv4(ip)
    host.connect_pcie_dev(nic)
    switch.connect_eth_peer_if(nic._eth_if)
    return host, nic


if DATA == "sine":
    data_arg = "sine"
    data_files = []
else:
    data_path = _repo / DATA
    data_arg = f"/tmp/guest/{data_path.name}"
    data_files = [system.ConfigFileArtifact(data_path.name, data_path)]


def add_app(host: corundum_sys.CorundumLinuxHost, cmds: list[str]) -> system.Application:
    app = system.GenericRawCommandApplication(host, cmds)
    # shows up in the guest as /tmp/guest/zbench (mode 0777)
    app.add_config_file(system.ConfigFileArtifact("zbench", zbench))
    for f in data_files:
        app.add_config_file(f)
    # both apps end on their own (handshake + END/DONE), so wait for both:
    # the simulation stops once the receiver has printed its results too
    app.wait = True
    host.add_app(app)
    return app


host0, nic0 = add_host("host0", "10.0.0.1")
host1, nic1 = add_host("host1", "10.0.0.2")

common = f"--mode {MODE} --w {W} --pkt {PKT} --data {data_arg} --timeout 60"
# In a synchronized run, once the first host's QEMU exits the other simulators
# can't advance any more, and whatever a guest hasn't yet written out of its
# serial console is lost: with poweroff -f straight after zbench, the last
# lines (the ZBENCH results) of the host that finishes first, and of the other
# host, can disappear (host0 finishes first in pingpong, host1 in stream). So
# both hosts wait a little (simulated time) after their results, which drains
# the console and lets the other host print too. The run still hangs at
# shutdown; scripts/run_sync.py ends it once both hosts have printed.
LINGER = "sleep 0.05"
if BENCH == "stream":
    add_app(host0, [
        # room for a burst while the single guest core is busy decompressing
        "sysctl -q -w net.core.rmem_max=16777216",
        f"/tmp/guest/zbench recv {common}",
        LINGER,
    ])
    add_app(host1, [f"/tmp/guest/zbench send {nic0._ip} {common} --count {COUNT} --rate-mbps {RATE}",
                    LINGER])
else:
    add_app(host0, [f"/tmp/guest/zbench echo {common}", LINGER])
    add_app(host1, [f"/tmp/guest/zbench pingpong {nic0._ip} {common} --count {COUNT}", LINGER])

# 2. Simulation Configuration (Map Components to Simulators)
sim = sim_helpers.simple_simulation(
    syst,
    compmap={
        system.FullSystemHost: qemu_sim.QemuSim,
        corundum_sys.CorundumNIC: corundum_sim.CorundumVerilatorNICSim,
        system.EthSwitch: net_sim.SwitchNet,
    },
)
# also the output directory: out/<name>/<run>/output/out.json
sim.name = f"zb-{BENCH}-{MODE}-w{W}-p{PKT}-" + ("sync" if SYNC else "nosync")
for s in sim.all_simulators():
    if isinstance(s, qemu_sim.QemuSim):
        # The guest kernel needs its initramfs (ahci driver) to mount /dev/sda1.
        s.initrd = str(img_dir / "boot" / "initrd")
    if isinstance(s, net_sim.SwitchNet):
        # wire bytes for compression ratio / link utilization (see zfp_udp.py
        # for why the path is set this way)
        s._relative_pcap_file_path = "../switch.pcap"
if SYNC:
    sim.enable_synchronization()

# 3. Instantiation Configuration
instance = inst_helpers.simple_instantiation(sim)
instantiations = [instance]
