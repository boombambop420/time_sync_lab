# Time Synchronization Across IoT Nodes

Two ESP32 nodes are synchronized to a Raspberry Pi with SNTP and with a PTP-style
two-way UDP exchange. Both nodes timestamp the same 1 Hz hardware pulse, and the
difference between their timestamps (B − A) is the measure of sync quality.

The report is in [`report/`](report/) as PDF and Word.

## Results in brief

| Scheme (15 s interval) | Median \|B − A\| | Worst | Edges over 5 ms |
|---|---|---|---|
| SNTP | 0.457 ms | 39.233 ms | 13.1% |
| Two-way, median of 10 | 1.006 ms | 25.730 ms | 18.0% |
| Two-way, minimum delay | 0.512 ms | 5.692 ms | 2.2% |
| Two-way, minimum delay, 10 ms RTT gate | 0.447 ms | 1.846 ms | 0% |

**The RTT gate result is an offline replay of the logs. No firmware with the gate
has been built or run.** The runs were separate and the Wi-Fi network was not
controlled, so part of the difference between schemes may be the network.

## Layout

| Path | Contents |
|---|---|
| `main/` | ESP32 firmware (ESP-IDF v5.5.2), credentials removed |
| `backups/` | Earlier firmware versions, credentials removed |
| `pi_scripts/` | Raspberry Pi UDP time server and pulse generator |
| `data/` | The 16 raw serial logs, unmodified, with `SHA256SUMS` |
| `analysis/analyze.py` | Rebuilds every figure, table and measured value |
| `analysis/instructor/sync.py` | Analysis module supplied with the lab, unmodified |
| `plots/` | Figures used in the report |
| `results/` | Report tables as CSV, and `summary.txt` with every computed value |
| `report/` | Word and PDF report |
| `docs/source_files.md` | List of imported firmware and Pi files |
| `tools/import_firmware.py` | Copies source from a working project and strips credentials |

### Two different programs

`analysis/instructor/sync.py` is the instructor's offline analysis module. It
provides `fit_skew`, `twoway` and the simulator. It is **not** the Raspberry Pi UDP
server, which is in `pi_scripts/`. `analyze.py` loads the instructor's file by its
full path and stops with an error if the required functions are missing, so a server
script with a similar name cannot be picked up by accident.

## Reproduce the analysis

Needs Python 3.10 or later. No hardware is required.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
(cd data && shasum -a 256 -c SHA256SUMS)     # confirm the raw logs are intact
python analysis/analyze.py                   # writes plots/ and results/
```

To run the instructor's simulations directly:

```bash
python analysis/instructor/sync.py sim_skew
python analysis/instructor/sync.py sim_twoway
```

Before comparing nodes, `analyze.py` checks every run for missing or repeated pulse
numbers, for intervals more than 200 µs from 1 s, and, where the clocks were
synchronized, for edges that sit closer in time to a different pulse number on the
other node. The only exclusion, holdover pulses 1619–1631, is declared with its reason
at the top of the script. Any problem outside it stops the run.

## Hardware

| Item | Detail |
|---|---|
| Nodes | Two ESP32 boards (chip revision v3.1), powered separately |
| Server and pulse source | Raspberry Pi 4 Model B |
| Pulse | 1 Hz, pigpio hardware PWM on GPIO18 (physical pin 12) |
| Pulse input | GPIO27 on both ESP32s, rising edge |
| Ground | Common to the Pi and both nodes |
| Network | iPhone hotspot, 2.4 GHz Wi-Fi |

```
Pi GPIO18 (pin 12) ---+---> ESP32 A, GPIO27
                      +---> ESP32 B, GPIO27
Pi GND ---------------+---- ESP32 A GND ---- ESP32 B GND
```

Addresses in these logs: Pi 172.20.10.8, node A 172.20.10.12, node B 172.20.10.9.

## Build and flash the firmware

Load the ESP-IDF v5.5.2 environment first, once per terminal:

```bash
. ~/esp/esp-idf/export.sh
idf.py --version
```

Then, from the repository root:

```bash
cp main/wifi_credentials.example.h main/wifi_credentials.h    # skip if it exists; then edit it
idf.py set-target esp32                                       # skip if sdkconfig exists
idf.py build
idf.py -p /dev/cu.usbserial-0001 flash                        # node A; use your own port
```

`wifi_credentials.h`, `sdkconfig` and `build/` are ignored by git. Compiled images
contain the password, so never commit them.

### Build an earlier version

The earlier versions are in `backups/`. `main/CMakeLists.txt` names the source file
that is compiled. To build an old version, put it in that file's place, use a
separate build folder, and restore the current version afterwards:

```bash
cp backups/<version>.c main/<file named in CMakeLists.txt>
idf.py -B build_old build
idf.py -B build_old -p <PORT> flash
git restore main/
```

A rebuilt image will not have the same ELF hash as the one in the logs, because the
credential lines, build time and folder are different.

## Raspberry Pi setup

Time server for the SNTP runs. `172.20.10.0/28` is the iPhone hotspot's subnet:

```bash
sudo apt install -y chrony
echo "allow 172.20.10.0/28" | sudo tee -a /etc/chrony/chrony.conf
sudo systemctl restart chrony
chronyc tracking          # the Pi's own clock state
sudo chronyc clients      # should list both nodes once they sync
```

Pulse. The pigpio daemon must be running before the generator starts:

```bash
sudo apt install -y pigpio python3-pigpio
sudo pigpiod
python3 pi_scripts/hardware_pulse.py
```

Without the script, `pigs hp 18 1 500000` starts an equivalent 1 Hz square wave on
GPIO18 and `pigs hp 18 0 0` stops it.

UDP server for the two-way runs, port 5005:

```bash
python3 pi_scripts/sync.py
```

## Capture serial logs

Start the pulse and the server first. Use one terminal per node, and stop with Ctrl+]:

```bash
mkdir -p captures
idf.py -p /dev/cu.usbserial-0001 monitor | tee captures/node_a_test.csv
idf.py -p /dev/cu.usbserial-4    monitor | tee captures/node_b_test.csv
```

Write new captures outside `data/`, so the original logs are never overwritten.

## Experiments

Each run logged both nodes' serial output at 115200 baud. Firmware is identified by
the ELF hash that each board prints at boot.

| Run | Logs | Firmware | Procedure |
|---|---|---|---|
| Baseline | `*_raw` | `15a33255e` | No sync, 922 edges |
| Temperature | `*_temp` | `15a33255e` | 120 s ambient, 120 s hand warming node A, then cooling |
| SNTP trial | `*_sntp` | `1fa4ffedf` | 25-edge trial, not used in the report |
| SNTP | `*_sntp_full` | `1fa4ffedf` | chrony on the Pi, 15 s interval, 626 edges |
| Two-way V1 | `*_ptp` | `ac87fcdc1` | 10 exchanges about 200 ms apart every 15 s. Node A lost sync after round 24 |
| Two-way V2 | `*_ptp_v2` | `0f884be7c` | Same, with mismatched replies discarded |
| Holdover | `*_holdover` | `ed64942df` | Sync, server stopped for about 25 min, then restarted |
| Asymmetry | `*_asymmetry` | `ed64942df` | Reply delay to node A of 0, 2, 10, 20, 50, then 0 ms |

### Asymmetry run

`tc netem` on the Pi delayed only UDP packets leaving port 5005 for 172.20.10.12,
which is node A. Set up the filter with no delay:

```bash
sudo tc qdisc replace dev wlan0 root handle 1: prio bands 3
sudo tc qdisc add dev wlan0 parent 1:3 handle 30: netem delay 0ms
sudo tc filter add dev wlan0 protocol ip parent 1: prio 1 u32 match ip dst 172.20.10.12/32 match ip protocol 17 0xff match ip sport 5005 0xffff flowid 1:3
sudo tc qdisc change dev wlan0 root handle 1: prio bands 3 priomap 1 1 1 1 1 1 1 1 1 1 1 1 1 1 1 1
```

The last line sends all other traffic to band 2, so only the filtered replies are
delayed. Change the delay at each stage (2, 10, 20, 50, then 0 ms), and remove the
configuration at the end:

```bash
sudo tc qdisc change dev wlan0 parent 1:3 handle 30: netem delay 10ms
sudo tc qdisc del dev wlan0 root
```

## Log format

| Line | Fields |
|---|---|
| Pulse, baseline and temperature | pulse, local µs |
| Pulse, SNTP | pulse, local µs, wall µs, synced |
| Pulse, two-way | pulse, local µs, min-delay wall µs, median wall µs, synced, [sync age µs] |
| `SYNC` | local µs, SNTP correction µs |
| `PTP_SAMPLE` | round, sample, t1, t2, t3, t4, RTT µs, offset µs |
| `PTP_SYNC` | round, valid samples, best RTT µs, min-delay offset, median offset |

t1 and t4 are node time; t2 and t3 are Pi time. The logs also contain boot messages
with the hotspot name, MAC addresses and a local user name, but no password.

## Limits

Timestamps are taken in software. Temperature, current draw and wired Ethernet were
not measured. The resync limits in the report (45 s for this pair, 22 s if two boards
drift in opposite directions) are conditional estimates, not guarantees.
