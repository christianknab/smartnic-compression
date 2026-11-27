# smartnic compression

This project is working on characterizig when offloading compression to a SmartNIC reduces latency and increases throughput. The ideal setup is using two FPGAs as SmartNICS on two servers. Step 1 is using Verilator and QEMU to simulate the setup with [SimBricks](https://simbricks.io):

```
 [QEMU host0] <-- PCIe --> Corundum NIC0 (Verilated RTL) <-- eth -|
                                                                  switch
 [QEMU host1] <-- PCIe --> Corundum NIC1 (Verilated RTL) <-- eth -|
```

- QEMU simulates the hosts (which is an Ubuntu guest with the `mqnic` driver)
- Corundum  is the NIC: the RTL is compiled with Verilator into `simb_corundum`, which talks PCIe to QEMU and Ethernet to the switch through SimBricks adapters.
  - The compressor will somehow go into this RTL
- SimBricks orchestrates these components together, defined in `experiments/`

## Setup

I tested this on a CloudLab Ubuntu 24.04 x86_64 node (Clemson c8220).

Make sure you clone the repo with the submodules
```
git clone --recursive <this repo> && cd smartnic-compression
```
If you dont then make sure to update them
```
git submodule update --init --recursive
```

To get all the dependecies for a fresh install of apt dependencies, conda env, corundum build, and mqnic build (takes like 20 min)
```
./setup.sh
```

Each shell, you need to activate the env... because *yay*, conda...
```
source env.sh
```

`setup.sh` puts everything it installs into `./.simbricks/` (which is gitignored)

If you edit the RTL or the adaptor, you need to rerun `./setup.sh corundum`

The root partition on CloudLab is pretty small, about 60 GB. If you need more, you can put the repo on the extra disk first:
`sudo /usr/local/etc/emulab/mkextrafs.pl /mydata && sudo chown $USER /mydata`, then clone or copy files to `/mydata`.

## Running

```sh
source env.sh
simbricks-run --verbose experiments/corundum_qemu_vp.py
```

Boots both hosts, loads `mqnic`, runs iperf host1 -> host0 and exits when the client finishes. All simulator output, including the guest consoles, is collected in `out/<sim name>/<run #>/output/out.json`. To read it:

```sh
scripts/show_output.py                       # newest run, everything
scripts/show_output.py -s host1 -g Mbits     # just the iperf client results
```

There are two kinds of modes
- `unsynchronized`: use this to functionally test the RTL and our driver changes
  - the latency/throughput numbers from this are useless because each sim runs at its own speed
- `synchronized`: we will have to use this to do any throughput or latency measurements so that slow sims don't distort the measurements
  - the simulated nic is very slow. the nic needs 250 million clk cycles per simulated second (runs at 250 MHz). The simulator only does 66,000 cycles per real second, so its like 3,800x slower than it should be.
  - can look at checkpointing the host state after booting? will need to use gem5 bc it can actually checkpoint, but might be much slower than QEMU. will need to try this next

## Compression in the NIC

`nic-app/rtl/` is our Corundum application block (`mqnic_app_block`), built into `simb_corundum` by `./setup.sh corundum` in place of Corundum's empty template. It sits on the interface datapath of both NICs as a bump in the wire: the sending NIC compresses, the receiving NIC decompresses, so the hosts and the `mqnic` driver never see compressed packets.

UDP datagrams to port 5555 that are marked with DSCP=13 and whose payload is a whole number of fp32 values (at least 16 bytes) are compressed. The sending app opts in per socket with `setsockopt(IPPROTO_IP, IP_TOS, 13 << 2)` (the ECN bits are ignored); the same traffic without the mark goes out uncompressed. Packets are compressed with fixed-rate ZFP: every block of 4 floats becomes `W` bits (21, 29 or 45). Everything else (TCP, ARP, other ports, fragments) passes through untouched.

- **TX**: `zfp_tx_codec.v`, spliced into our copy of `mqnic_interface_tx.v` between the DMA read stream and Corundum's TX checksum offload. The compressed size follows from the header alone, so it rewrites the IP/UDP lengths and IP checksum up front and streams the packet through; it then hands Corundum a checksum command so the UDP checksum covers the compressed packet. Compressed packets are marked with the IP reserved flag bit.
- **RX**: `zfp_rx_codec.v`, in `mqnic_app_block.v` ahead of Corundum's RX checksum. It decodes the blocks, restores the original header and sets the UDP checksum to 0 (lossy data can never match the sender's checksum).
- **Wire format**: the compressed UDP payload starts with a 6-byte header (original length, `W`, version) followed by the packed blocks, LSB first. See the top of `zfp_tx_codec.v`.
- **Which packets get decompressed**: RX doesn't look at the DSCP. TX sets the IP reserved flag bit on every packet it compresses, and RX decompresses only packets with that bit and a valid codec header, then clears the bit.
- **Settings**: port, DSCP and `W` are in `zfp_config.vh`; both NICs must use the same port and `W`. To build the NIC with another `W` without editing the file: `ZFP_BLOCK_BITS=45 ./setup.sh corundum`.
- **Encoder/decoder**: `zfp_encode.sv` / `zfp_decode.sv` wrap the ZFP cores `zfp_comp.sv` / `zfp_decomp.sv`: 4 floats in (value 0 in bits [31:0]), `W` bits out, `out_valid` a fixed number of cycles after `in_valid`, no stall input. The codec wrappers handle any latency.

Packets are handled one at a time, with about 7 idle cycles per packet while the header is buffered.

Testbench (TX codec -> Corundum's unmodified checksum block -> RX codec, random gaps and stalls, every frame compared byte for byte against a Python model):

```sh
nic-app/tb/run.sh                  # all W; output in nic-app/tb/build/
nic-app/tb/run.sh 29               # one configuration
nic-app/tb/run.sh --skip-payload   # framing/checksums only, not the ZFP bytes
```

`encode_block()`/`decode_block()` in `nic-app/tb/zfp_vectors.py` are a bit-exact model of the ZFP RTL; any change to the cores' output needs a matching change there.

End-to-end test in the full simulation (host1 sends float datagrams, host0 checks each one byte for byte against the model, plus passthrough cases):

```sh
simbricks-run --verbose experiments/zfp_udp.py                 # NIC built with the default W=29
ZFP_W=45 simbricks-run --verbose experiments/zfp_udp.py        # after ZFP_BLOCK_BITS=45 ./setup.sh corundum
scripts/show_output.py -s host0 -g recv:
tcpdump -nn -r out/zfp-w29-nosync/0/switch.pcap udp            # compressed sizes on the wire
```

`trunc_codec.v` (the earlier fp32 -> bf16 truncation test) is no longer built.

## Benchmarking

Compares three ways of sending fp32 arrays from host1 to host0 over UDP:

| `MODE` | What happens | NIC involved? |
|---|---|---|
| `raw` | plain UDP, no compression | no (packets pass through) |
| `cpu` | the app compresses before `sendto` and decompresses after `recvfrom`, in software | no |
| `nic` | the app sends plain floats marked with DSCP 13, and the NICs compress/decompress | yes |

The software coder (`scripts/guest/zfp_sw.c`) is bit-exact with the RTL, so `cpu` and `nic` produce the same bytes on the wire and the same decoded data; only *where* the work happens differs.

All commands below are run from the repo root after `source env.sh`.

### 1. Sanity checks w/o sim

```sh
nic-app/tb/run.sh                 # RTL codec vs the Python model, with W set
scripts/test_zfp_sw.py            # C software coder vs the Python model, bit for bit
```

they should pass

### 2. Compression ratio and error (no sim)

The ratio and error depend only on the data and `W`, not on the network, so measure them directly on the host:

```sh
gcc -O2 -o /tmp/zbench scripts/guest/zbench.c scripts/guest/zfp_sw.c -lm
for w in 21 29 45; do
  /tmp/zbench quality --w $w --pkt 1472 --data zfp_compress_decompress/32_2048.bin
done
```

Each prints a `ZBENCH {...}` line with `payload_ratio` (including the 6-byte header per packet), `max_abs_err`, `max_rel_err`, `rmse`, `psnr_db` and `roundtrip_ns_per_float` (CPU cost of the software coder on this machine). `--data` takes any file of little-endian fp32 values, or `sine` for a generated signal.

### 3. Network benchmarks in the simulation

`experiments/zfp_bench.py` boots both hosts and runs `zbench` on them. Everything is set with environment variables:

| Variable | Values | Default |
|---|---|---|
| `BENCH` | `stream` (throughput) or `pingpong` (round-trip latency) | `stream` |
| `MODE` | `raw`, `cpu`, `nic` | `raw` |
| `ZFP_W` | `21`, `29`, `45` (bits per 4 floats: 6.1x, 4.4x, 2.8x) | `29` |
| `PKT` | uncompressed payload bytes per datagram, multiple of 4, 16-1472 | `1472` |
| `COUNT` | number of datagrams (stream) or round trips (pingpong) | `2000` / `200` |
| `RATE` | stream only: offered payload rate in Mbit/s, `0` = as fast as possible | `0` |
| `DATA` | fp32 file relative to the repo, or `sine` | `zfp_compress_decompress/32_2048.bin` |
| `SIMB_SYNC` | `1` = synchronized (real timing, very slow), `0` = not | `0` |

Examples:

```sh
# throughput, each mode
MODE=raw simbricks-run --verbose experiments/zfp_bench.py
MODE=cpu simbricks-run --verbose experiments/zfp_bench.py
MODE=nic simbricks-run --verbose experiments/zfp_bench.py

# latency with small packets
BENCH=pingpong MODE=nic PKT=256 simbricks-run --verbose experiments/zfp_bench.py

# if you want to change the compression rate the NIC has to be rebuilt
ZFP_BLOCK_BITS=45 ./setup.sh corundum
MODE=nic ZFP_W=45 simbricks-run --verbose experiments/zfp_bench.py
```

Each run lands in `out/zb-<bench>-<mode>-w<W>-p<PKT>-<sync|nosync>/<run #>/`, with the guests' output in `output/out.json` and every data frame on the wire in `switch.pcap`. Look at one run:

```sh
scripts/show_output.py out/zb-stream-nic-w29-p1472-nosync/0 -g ZBENCH
```

The receiver checks every packet it gets against the expected decoded data (`verified` vs `corrupt`), so a run with `corrupt > 0` means something in the datapath is broken.

### 4. Collect results

```sh
scripts/collect.py                # every out/zb-* run -> results.csv
scripts/collect.py out/zb-stream-* -o stream.csv
```

One row per run. The main columns:

| Column | Meaning |
|---|---|
| `wire_ratio` | original payload bytes / UDP payload bytes actually on the wire (from `switch.pcap`) |
| `recv_goodput_mbps` | uncompressed data delivered to the receiving app per second (*effective throughput*) |
| `recv_udp_mbps` | UDP payload bits per second that crossed the link |
| `link_util` | wire bits (incl. Ethernet framing) / (16 Gb/s x receive time); change the line rate with `--link-gbps` |
| `recv_loss` | fraction of datagrams that never arrived |
| `send_cpu_util`, `recv_cpu_util` | CPU time / elapsed time on each host (each guest has 1 core) |
| `send_cpu_s_per_gb`, `recv_cpu_s_per_gb` | CPU seconds per GB of uncompressed data |
| `send_codec_s`, `recv_codec_s` | time spent in the software coder (cpu mode only) |
| `pp_rtt_median_us`, `pp_rtt_p99_us`, ... | round-trip latency, app to app, including compression on both ends |
| `recv_max_abs_err`, `recv_psnr_db`, ... | error of the decoded data vs the original |

### Synchronized vs unsynchronized

**Only synchronized runs (`SIMB_SYNC=1`) give meaningful timing.** Unsynchronized runs are fine for checking that everything works (ratio, `verified`, error), but goodput, latency, CPU utilization and loss are not real there: each simulator runs at its own speed, so the receiver can fall behind and drop packets.

Synchronized runs are about 3,800x slower than real time, so 1 simulated second takes about an hour. Keep them small (e.g. `COUNT=200` for stream, `COUNT=20` for pingpong) and run several at once in separate shells; the machine has plenty of cores. Booting the guests also counts toward that time, so try one small run first to see how long a synchronized run takes:

```sh
SIMB_SYNC=1 BENCH=pingpong MODE=nic PKT=256 COUNT=20 simbricks-run --verbose experiments/zfp_bench.py
```

### Known caveats

- QEMU's synchronized mode models CPU time as a fixed number of instructions per nanosecond (3 GHz), so software compression time is approximate, not cycle-accurate.
- The simulated Ethernet link has latency but no bandwidth limit; the only limit is the NIC's 64-bit x 250 MHz datapath. In practice the host is likely the bottleneck, so compression shows up as fewer bytes on the wire and less link time, not as higher goodput.
- The software coder is a direct port of the RTL's serial bit-plane loop (about 150 ns per float to compress and decompress on the CloudLab host), not an optimized CPU implementation.

FYI, interrupted runs can leave sims running (sync-mode QEMU ignores SIGTERM). Check with `pgrep -af 'simb_|qemu-system'` and `kill -9` anything left running.
