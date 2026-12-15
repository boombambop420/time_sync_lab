#!/usr/bin/env python3
"""Rebuild every measured value, table and figure in the time-sync report.

    python analysis/analyze.py            # run from the repository root

Reads   data/node_{a,b}_*.csv  and the instructor's analysis/instructor/sync.py
Writes  plots/fig*.png, results/table*.csv and results/summary.txt

The instructor's sync.py is an offline analysis module (fit_skew, twoway and a
simulator). It is NOT the Raspberry Pi UDP time server, which lives in
pi_scripts/. It is loaded by explicit path, so the two can never be confused.
"""
import argparse
import csv
import importlib.util
import logging
import re
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

logging.getLogger("matplotlib.font_manager").setLevel(logging.ERROR)
ROOT = Path(__file__).resolve().parents[1]

ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
ap.add_argument("--data", type=Path, default=ROOT / "data")
ap.add_argument("--plots", type=Path, default=ROOT / "plots")
ap.add_argument("--results", type=Path, default=ROOT / "results")
args = ap.parse_args()
args.plots.mkdir(parents=True, exist_ok=True)
args.results.mkdir(parents=True, exist_ok=True)

GATE_US = 10_000          # reject a sync round whose best RTT is above this
BUDGET_MS = 5.0           # scenario S1
INTERVAL_S = 15
NOMINAL_US = 1_000_000    # one pulse period
PERIOD_TOL_US = 200       # a healthy interval is 1 s within this

# The only pulses left out of any comparison. The script stops if a log shows bad
# intervals outside this list, or if a listed span is not exactly what the logs show.
EXCLUSIONS = {
    "holdover": (1619, 1631, "seven extra triggers on each node, which shift the numbering at different points"),
}

_log = []


def say(*parts):
    line = " ".join(str(p) for p in parts)
    print(line)
    _log.append(line)


def write_table(name, rows):
    with open(args.results / f"{name}.csv", "w", newline="", encoding="utf-8") as fh:
        csv.writer(fh, lineterminator="\n").writerows(rows)


def load_instructor_module():
    path = Path(__file__).resolve().parent / "instructor" / "sync.py"
    spec = importlib.util.spec_from_file_location("instructor_sync", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    missing = [f for f in ("fit_skew", "twoway", "make_clock", "simulate_exchange") if not hasattr(mod, f)]
    if missing:
        raise SystemExit(f"{path} lacks {missing}. Is it the Pi UDP server by mistake?")
    return mod


sync = load_instructor_module()


# =========================================================== reading the logs
class Log:
    """One node's serial log, from its last boot onwards.

    pulses   columns: id, local_us, [min_wall, median_wall | wall], synced, [sync_age]
    samples  PTP_SAMPLE: round, k, t1, t2, t3, t4, rtt, offset
    syncs    PTP_SYNC:   round, n_valid, best_rtt, min_offset, median_offset
             SYNC:       local_us, correction_us   (SNTP runs)
    """

    def __init__(self, node, run):
        text = (args.data / f"node_{node}_{run}.csv").read_text(errors="replace")
        pulses, samples, syncs, self.events, started = [], [], [], [], False
        for line in text.splitlines():
            if line.startswith("Pulse,"):                    # header printed after boot
                pulses, samples, syncs, self.events, started = [], [], [], [], True
            elif not started:
                continue
            elif re.fullmatch(r"\d+(,\d+)+", line):
                pulses.append([int(v) for v in line.split(",")])
            elif line.startswith("PTP_SAMPLE,"):
                samples.append([int(v) for v in line.split(",")[1:]])
            elif line.startswith(("PTP_SYNC,", "SYNC,", "INITIAL_SYNC,")):
                syncs.append([int(v) for v in line.split(",")[1:]])
            elif line.startswith("PTP_"):
                self.events.append(line)
        widths = {len(p) for p in pulses}
        if len(widths) != 1:
            raise SystemExit(f"node_{node}_{run}: damaged pulse rows, widths {widths}")
        self.pulses = np.array(pulses, dtype=np.int64)
        self.samples = np.array(samples, dtype=np.int64)
        self.syncs = syncs
        self.id, self.local = self.pulses[:, 0], self.pulses[:, 1]
        self.wall = self.pulses[:, 2] if self.pulses.shape[1] > 2 else None
        ip = re.findall(r"\((\d+)\) esp_netif_handlers: sta ip: ([\d.]+)", text)
        self.ip_ms, self.ip = (int(ip[-1][0]), ip[-1][1]) if ip else (None, None)
        self.firmware = re.findall(r"ELF file SHA256:\s+(\w+)", text)[-1]


RUNS = ("raw", "temp", "sntp", "sntp_full", "ptp", "ptp_v2", "holdover", "asymmetry")
LOGS = {r: {n: Log(n, r) for n in "ab"} for r in RUNS}


# ================================================= pulse-pairing validation
def trim_startup(run):
    """Drop leading pulses taken before both nodes had a first sync."""
    a, b = LOGS[run]["a"], LOGS[run]["b"]
    if a.wall is None or len(a.id) != len(b.id):
        return 0
    both = (a.pulses[:, -1 if a.pulses.shape[1] == 4 else 4] == 1) & (b.pulses[:, -1 if b.pulses.shape[1] == 4 else 4] == 1)
    if not both.any():
        raise SystemExit(f"{run}: the nodes are never synchronized at the same time")
    start = int(np.argmax(both))
    if not both[start:].all():
        raise SystemExit(f"{run}: a node reports losing sync after pulse {a.id[start]}")
    for log in (a, b):
        log.pulses = log.pulses[start:]
        log.id, log.local, log.wall = log.pulses[:, 0], log.pulses[:, 1], log.pulses[:, 2]
    return start


def check_ids(ids):
    """Duplicate and missing pulse identifiers in one log."""
    step = np.diff(ids)
    return ids[1:][step <= 0].tolist(), [int(i) for a, s in zip(ids[:-1], step) if s > 1 for i in range(a + 1, a + s)]


def validate_pair(run):
    """Return a mask of pulse numbers that are safe to compare between nodes.

    1. Identifiers in each log must run 1, 2, 3 ... with no repeat or gap.
    2. Each interval must be 1 s. Short ones mean extra (duplicate) edges, long
       ones mean missed edges. Numbering can be shifted anywhere between the first
       and last bad interval, so that whole span has to be left out. It must match
       an entry in EXCLUSIONS exactly; anything else stops the script.
    3. With a synchronized clock on both nodes, edge n on A must be closer in
       wall time to edge n on B than to any other edge on B.
    """
    a, b = LOGS[run]["a"], LOGS[run]["b"]
    for n, log in (("a", a), ("b", b)):
        dup, gap = check_ids(log.id)
        if dup or gap:
            raise SystemExit(f"{run} node {n}: duplicate ids {dup[:5]}, missing ids {gap[:5]}")
    if not np.array_equal(a.id, b.id):
        raise SystemExit(f"{run}: the two logs cover different pulse numbers")
    bad, extra, missed = [], {}, {}
    for n, log in (("a", a), ("b", b)):
        d = np.diff(log.local)
        wrong = np.abs(d - NOMINAL_US) > PERIOD_TOL_US
        bad += log.id[1:][wrong].tolist()
        # edges seen minus seconds elapsed, over the disturbed span
        extra[n] = int(wrong.sum() - round(d[wrong].sum() / 1e6)) if wrong.any() else 0
        missed[n] = int((d > 1.5 * NOMINAL_US).sum())
    if extra["a"] != extra["b"]:                 # numbering would stay shifted afterwards
        raise SystemExit(f"{run}: net extra edges differ between nodes ({extra}); numbering no longer lines up")
    found, declared = (min(bad), max(bad)) if bad else None, EXCLUSIONS.get(run, (None,))[:2]
    if found != (declared if run in EXCLUSIONS else None):
        raise SystemExit(f"{run}: bad intervals span pulses {found}, but EXCLUSIONS lists {EXCLUSIONS.get(run)}")
    ok = np.ones(len(a.id), bool)
    if bad:
        ok &= ~((a.id >= found[0]) & (a.id <= found[1]))
    mismatched = None
    if a.wall is not None:
        # full search: corrections step the clock, so wall times need not be sorted
        j = np.abs(b.wall[None, :] - a.wall[:, None]).argmin(axis=1)
        mismatched = a.id[b.id[j] != a.id]
        if np.isin(mismatched, a.id[ok]).any():
            raise SystemExit(f"{run}: edges outside the excluded span are mispaired, first at {mismatched[:3].tolist()}")
    say(f"{run:10s} edges={len(a.id):4d}  duplicate ids=0 missing ids=0  missed edges A/B={missed['a']}/{missed['b']}  "
        f"extra edges A/B={extra['a']}/{extra['b']}  excluded={'none' if not bad else f'{min(bad)}-{max(bad)}'}  "
        f"wrong-number pairs={'n/a (no shared clock)' if mismatched is None else len(mismatched)}")
    return ok


say("== Pulse-pairing validation")
dropped = {r: trim_startup(r) for r in RUNS}
say(f"pulses dropped before the first sync: {sum(dropped.values())}")
for r, (lo, hi, why) in EXCLUSIONS.items():
    say(f"declared exclusion: {r} pulses {lo}-{hi}, {why}")
OK = {r: validate_pair(r) for r in RUNS}


# =================================================================== helpers
def skew(local):
    """ppm against the pulse, using the instructor's fit_skew."""
    return sync.fit_skew((local - local[0]) / 1e6, np.arange(len(local), dtype=float))


def stats(us):
    a = np.abs(us) / 1e3
    return dict(n=len(a), median=np.median(a), mean=a.mean(), rms=np.sqrt((a**2).mean()),
                p95=np.percentile(a, 95), worst=a.max(), over=100 * (a > BUDGET_MS).mean())


def show(label, us):
    s = stats(us)
    say(f"{label:44s} n={s['n']:4d} median={s['median']:.3f} mean={s['mean']:.3f} rms={s['rms']:.3f} "
        f"p95={s['p95']:.3f} worst={s['worst']:.3f} ms  over 5 ms={s['over']:.1f}%")
    return s


def theil_sen(x, y):
    i, j = np.triu_indices(len(x), 5)
    return np.median((y[j] - y[i]) / (x[j] - x[i]))


def best_sample_time(log):
    out = []
    for s in log.syncs:
        q = log.samples[log.samples[:, 0] == s[0]]
        out.append(q[np.argmin(q[:, 6]), 2] / 1e6)
    return np.array(out)


def last_reply(log):
    """Local time of the last reply in each sync round. The correction follows it."""
    return np.array([log.samples[log.samples[:, 0] == y[0]][-1, 5] for y in log.syncs])


def active_sync(log):
    """Index of the sync round that was actually in force at each logged pulse.

    The firmware prints wall = local + offset, so wall - local gives the offset in
    use. A round can only be in force after its last reply. If two rounds produced
    identical offsets, the newest one that had finished is taken; the resulting
    clock reading is the same either way. Pulses before the first sync have been
    dropped by trim_startup().
    """
    y, done = np.array(log.syncs), last_reply(log)
    used = np.stack([log.pulses[:, 2] - log.local, log.pulses[:, 3] - log.local], axis=1)
    idx = np.empty(len(used), int)
    for i, u in enumerate(used):
        hit = np.flatnonzero((y[:, 3:5] == u).all(axis=1) & (done <= log.local[i]))
        if len(hit) == 0:
            raise SystemExit(f"pulse {log.id[i]} uses an offset that no finished sync round produced")
        idx[i] = hit[-1]
    if (np.diff(idx) < 0).any():
        raise SystemExit("sync rounds are not in time order")
    return idx


def applied_time(log, act):
    """Local time each round came into force, and whether the log recorded it.

    Where the firmware logged SyncAge_us the time is exact. The V1 and V2 logs have
    no such column. There the round's last reply is used; the correction came about
    0.2 s or more after it, so ages are slightly overestimated, never under.
    """
    t = last_reply(log).astype(float)
    if log.pulses.shape[1] < 6:
        return t, False
    for k in np.unique(act):
        i = np.flatnonzero(act == k)[0]
        t[k] = log.local[i] - log.pulses[i, 5]
    return t, True


def replay_gate(log, limit_us):
    """Min-delay wall clock if rounds with best RTT > limit had been ignored.

    At each pulse, only rounds already in force in the real log are considered,
    and the newest accepted one is used, so no later information leaks back.
    Pulses before the first accepted round have no valid time (valid=False).
    """
    y = np.array(log.syncs)
    accepted = y[:, 2] <= limit_us
    newest = np.maximum.accumulate(np.where(accepted, np.arange(len(y)), -1))
    act = active_sync(log)
    use = newest[act]
    assert (use <= act).all()
    valid = use >= 0
    wall = np.where(valid, log.local + y[np.maximum(use, 0), 3], 0)
    applied, _ = applied_time(log, act)
    age = np.where(valid, (log.local - applied[np.maximum(use, 0)]) / 1e6, np.inf)
    return wall, valid, accepted, age


# check the firmware's own RTT and offset columns against the supplied twoway()
for r in ("ptp", "ptp_v2", "asymmetry", "holdover"):
    for n in "ab":
        S = LOGS[r][n].samples
        off, dly = sync.twoway(S[:, 2], S[:, 3], S[:, 4], S[:, 5])
        assert np.abs(off - S[:, 7]).max() <= 1 and np.abs(2 * dly - S[:, 6]).max() <= 1
say("\nAll logged RTT and offset values match the supplied twoway() to within 1 us")

say("\n== Network identity and firmware image per run")
for r in RUNS:
    a, b = LOGS[r]["a"], LOGS[r]["b"]
    say(f"{r:10s} firmware A/B={a.firmware}/{b.firmware}  ip A/B={a.ip}/{b.ip}  boot-to-IP ms A/B={a.ip_ms}/{b.ip_ms}")
NETEM_IP = "172.20.10.12"
target = [n.upper() for n in "ab" if LOGS["asymmetry"][n].ip == NETEM_IP]
say(f"netem target {NETEM_IP} is node {target}")
assert target == ["A"]

# =============================================================== A. skew
say("\n== A. Skew against the shared pulse (ppm)")
SKEW_RUNS = ["raw", "temp", "sntp_full", "ptp", "ptp_v2", "holdover", "asymmetry"]
by_run = {}
for r in SKEW_RUNS:
    stop = len(OK[r]) if OK[r].all() else int(np.argmin(OK[r]))       # up to any disturbance
    by_run[r] = [skew(LOGS[r][n].local[:stop])[1] for n in "ab"]
    say(f"{r:10s} A={by_run[r][0]:7.3f}  B={by_run[r][1]:7.3f}  B-A={by_run[r][1] - by_run[r][0]:6.3f}")
sA, sB = by_run["raw"]
write_table("table1_free_running_skew", [
    ["Metric", "Node A", "Node B", "B − A"],
    ["Skew (ppm)"] + [f"{v:.3f}" for v in (sA, sB, sB - sA)],
    ["Drift (ms/hour)"] + [f"{v * 3.6:.2f}" for v in (sA, sB, sB - sA)],
    ["Drift (s/day)"] + [f"{v * 0.0864:.3f}" for v in (sA, sB, sB - sA)]])
A, B = LOGS["raw"]["a"].local, LOGS["raw"]["b"].local
rel = (B - A - (B[0] - A[0])).astype(float)
x = np.arange(len(rel))
say(f"baseline B-A: {sB - sA:.3f} ppm = {(sB - sA) * 3.6:.2f} ms/hour; gained {rel[-1] / 1e3:.3f} ms in {x[-1]} s; "
    f"fit residual {np.std(rel - np.polyval(np.polyfit(x, rel, 1), x)):.1f} us rms")
say(f"per-node fit residual A={skew(A)[2] * 1e6:.1f} B={skew(B)[2] * 1e6:.1f} us rms; end points {(A[-1]-A[0])/1e3-921e3:.1f} and {(B[-1]-B[0])/1e3-921e3:.1f} ms")
for n, v in (("A", A), ("B", B)):
    say(f"baseline {n}: first 100 s {skew(v[:100])[1]:.2f} ppm, last 100 s {skew(v[-100:])[1]:.2f} ppm")
# raw/temp have no shared clock, so show how little a one-pulse numbering slip could matter
for k in (-1, 1):
    a_, b_ = (A[1:], B[:-1]) if k < 0 else (A[:-1], B[1:])
    say(f"  if numbering slipped by {k:+d}: B-A = {skew(b_)[1] - skew(a_)[1]:.3f} ppm")

rows = [["Window", "Node A (warmed)", "Node B (control)", "B − A"]]
for label, lo, hi in (("Ambient, 0–120 s", 0, 120), ("Hand warming, 120–240 s", 120, 240), ("Cooling, 240–385 s", 240, 385)):
    a, b = LOGS["temp"]["a"].local[lo:hi], LOGS["temp"]["b"].local[lo:hi]
    rows.append([label, f"{skew(a)[1]:.3f}", f"{skew(b)[1]:.3f}", f"{np.polyfit(np.arange(hi - lo), b - a, 1)[0]:.3f}"])
    say("  ".join(rows[-1]))
write_table("table2_warming_trial", rows)
say(f"change in B-A while warming: {float(rows[2][3]) - float(rows[1][3]):+.3f} ppm")

# ======================================================= rates against Pi time
say("\n== Rate against Pi time (ppm, + means the node runs fast)")
pi_rate, corr = {}, {}
for n in "ab":
    y = LOGS["sntp_full"][n].syncs
    t = np.array([s[0] for s in y]) / 1e6
    c = np.array([s[1] for s in y[1:]])
    pi_rate["sntp_full", n] = -np.median(c / np.diff(t))
    corr[n] = dict(n=len(c), median=np.median(np.abs(c)) / 1e3, mean=np.abs(c).mean() / 1e3, worst=np.abs(c).max() / 1e3,
                   interval=np.diff(t).mean(), first=c[0] / 1e3, last=c[-4:] / 1e3)
for r in ("ptp", "ptp_v2", "asymmetry"):
    for n in "ab":
        if r == "asymmetry" and n == "a":
            continue                                   # A carries the injected delay
        log = LOGS[r][n]; y = np.array(log.syncs); t = best_sample_time(log)
        clean = y[:, 2] < np.percentile(y[:, 2], 75)
        pi_rate[r, n] = -theil_sen(t[clean], y[clean, 3].astype(float))
gained = {}
for n in "ab":
    log = LOGS["holdover"][n]; y = np.array(log.syncs); t = best_sample_time(log)
    k = int(np.argmax(np.diff(t)))                     # the outage
    gained[n] = (-(y[k + 1, 3] - y[k, 3]) / 1e3, t[k + 1] - t[k])
    pi_rate["holdover", n] = gained[n][0] * 1e3 / gained[n][1]
for (r, n), v in pi_rate.items():
    say(f"{r:10s} {n.upper()} vs Pi {v:6.2f}   vs pulse {by_run[r]['ab'.index(n)]:6.2f}   gap {v - by_run[r]['ab'.index(n)]:5.1f}")
RATE = max(pi_rate.values())
assert min(pi_rate.values()) > 0                       # both boards fast in every run
say(f"fastest {RATE:.1f} ppm; both nodes ran fast against the Pi in every synchronized run")

# ============================================================ B. SNTP
say("\n== B. SNTP")
write_table("table3_sntp_corrections", [
    ["Metric", "Node A", "Node B"]] + [[lab] + [f"{corr[n][k]:.3f}" for n in "ab"] for lab, k in (
        ("Median size (ms)", "median"), ("Mean size (ms)", "mean"), ("Largest (ms)", "worst"), ("Mean interval (s)", "interval"))] + [
    ["Skew from median correction rate (ppm)"] + [f"{pi_rate['sntp_full', n]:.1f}" for n in "ab"],
    ["Skew against the pulse, same run (ppm)"] + [f"{v:.1f}" for v in by_run["sntp_full"]]])
for n in "ab":
    say(f"{n.upper()}: {corr[n]['n']} corrections, first {corr[n]['first']:.3f} ms, last four {np.round(corr[n]['last'], 1).tolist()} ms")
say(f"drift per 15 s at {RATE:.1f} ppm = {RATE * INTERVAL_S / 1e3:.2f} ms")
sep = {r: LOGS[r]["b"].wall - LOGS[r]["a"].wall for r in RUNS if LOGS[r]["a"].wall is not None}
sep["median"] = LOGS["ptp_v2"]["b"].pulses[:, 3] - LOGS["ptp_v2"]["a"].pulses[:, 3]
S = {"sntp": show("SNTP", sep["sntp_full"])}
show("  first 540 edges", sep["sntp_full"][:540])
show("  last 86 edges", sep["sntp_full"][540:])

# ========================================================= C. two-way exchange
say("\n== C. Two-way exchange")
act = {r: {n: active_sync(LOGS[r][n]) for n in "ab"} for r in ("ptp", "ptp_v2", "asymmetry", "holdover")}
last_round = len(LOGS["ptp"]["a"].syncs) - 1
v1_stop = int(np.flatnonzero(act["ptp"]["a"] == last_round)[0])       # first pulse on A's final sync
S["v1"] = show("V1 min delay, all", sep["ptp"])
S["v1_ok"] = show(f"V1, first {v1_stop} edges (A still synchronizing)", sep["ptp"][:v1_stop])
show(f"V1, last {len(sep['ptp']) - v1_stop} edges (A running free)", sep["ptp"][v1_stop:])
ev = LOGS["ptp"]["a"].events
say(f"V1 node A: {sum('MISMATCH' in e for e in ev)} mismatched replies, {sum('INSUFF' in e for e in ev)} rounds rejected, last good round {LOGS['ptp']['a'].syncs[-1][0]}")
S["v2"] = show("V2 min delay", sep["ptp_v2"])
S["med"] = show("V2 median", sep["median"])
for n in "ab":
    q = LOGS["ptp_v2"][n]
    say(f"V2 {n.upper()}: {len(q.samples)} valid exchanges, {len(q.syncs)} rounds, {len(q.events)} errors, min RTT {q.samples[:, 6].min() / 1e3:.3f} ms")
write_table("table4_two_way_filters", [
    ["Metric", "V1 min delay, all", f"V1 min delay, first {v1_stop} edges", "V2 min delay", "V2 median"]] + [
    [lab] + [f"{S[c][k]:.3f}" for c in ("v1", "v1_ok", "v2", "med")] for lab, k in (
        ("Median (ms)", "median"), ("Mean (ms)", "mean"), ("RMS (ms)", "rms"), ("Worst (ms)", "worst"))] + [
    ["Edges over 5 ms"] + [f"{S[c]['over']:.1f}%" for c in ("v1", "v1_ok", "v2", "med")]])
say(f"V2 min delay vs SNTP: RMS lower by {100 * (1 - S['v2']['rms'] / S['sntp']['rms']):.1f}%")
t0 = {r: LOGS[r]["a"].wall[0] / 6e7 for r in ("sntp_full", "ptp_v2")}
say(f"V2 started {t0['ptp_v2'] - t0['sntp_full']:.0f} min after the SNTP run")

sd = []
for n in "ab":
    q = LOGS["ptp_v2"][n].samples
    for k in np.unique(q[:, 0]):
        g = q[q[:, 0] == k]
        sd.append((g[:, 6].std(ddof=1) / 1e3, g[:, 7].std(ddof=1) / 1e3))
sd = np.array(sd)
say(f"jitter: {len(sd)} rounds, correlation {np.corrcoef(sd.T)[0, 1]:.2f}, median offset SD / RTT SD {np.median(sd[:, 1] / sd[:, 0]):.2f}")

say("\n-- supplied simulator, same seed as sync.py")
rng = np.random.default_rng(0)
ref = np.arange(0, 600, 10.0)
say(f"sim_skew: recovered {sync.fit_skew(sync.make_clock(0.012, 35.0, rng, jitter_s=0.0005)(ref), ref)[1]:.2f} ppm (true 35)")
rng = np.random.default_rng(0)
for j in (0.0001, 0.001, 0.005):
    off, _ = sync.simulate_exchange(0.012, 0.004, j, 200, rng)
    say(f"sim_twoway: path jitter {j * 1e3:.1f} ms -> offset SD {off.std() * 1e3:.2f} ms")
off, _ = sync.simulate_exchange(0.012, 0.004, 0.0002, 200, rng, asym=0.002)
say(f"sim_twoway: asym=0.002 -> offset {off.mean() * 1e3:.1f} ms (true 12)")

say("\n-- asymmetry by phase")
la, lb = LOGS["asymmetry"]["a"], LOGS["asymmetry"]["b"]
ya, yb = np.array(la.syncs), np.array(lb.syncs)
ra, rb = ya[act["asymmetry"]["a"], 0], yb[act["asymmetry"]["b"], 0]
PHASES = [(0, 1, 14), (2, 16, 21), (10, 24, 32), (20, 33, 40), (50, 41, 48), (-1, 49, 57)]   # delay ms, first, last round of A
asym, base = {}, None
for d, lo, hi in PHASES:
    in_a, in_b = (ya[:, 0] >= lo) & (ya[:, 0] <= hi), (yb[:, 0] >= lo) & (yb[:, 0] <= hi)
    rtt = np.median(ya[in_a, 2])
    m = np.isin(ra, ya[in_a & (ya[:, 2] < rtt + 4000), 0]) & np.isin(rb, yb[in_b & (yb[:, 2] < GATE_US), 0])
    v = sep["asymmetry"][m] / 1e3
    base = np.median(v) if base is None else base
    asym[d] = dict(shift=np.median(v) - base, q=np.percentile(v, [25, 75]) - base, rtt=rtt / 1e3, n=int(m.sum()), raw=v * 1e3)
    say(f"{'removed' if d < 0 else f'+{d} ms':8s} shift {asym[d]['shift']:7.3f} ms  middle half {asym[d]['q'][0]:.2f} to {asym[d]['q'][1]:.2f}"
        f"  A best RTT {asym[d]['rtt']:.2f} ms (rise {asym[d]['rtt'] - asym[0]['rtt']:.1f})  n={asym[d]['n']}")
f2 = lambda v: f"{v:.2f}".replace("-", "−")
ds = [0, 2, 10, 20, 50]
write_table("table5_asymmetry", [
    ["Injected delay A (ms)"] + [str(d) for d in ds], ["Expected shift, A/2 (ms)"] + [f"{d / 2:g}" for d in ds],
    ["Measured median shift (ms)"] + ["0"] + [f2(asym[d]["shift"]) for d in ds[1:]],
    ["Middle half of edges (ms)"] + [f"{f2(asym[d]['q'][0])} to {f2(asym[d]['q'][1])}" for d in ds],
    ["Node A median best RTT (ms)"] + [f2(asym[d]["rtt"]) for d in ds]])
S["asym"] = show("edges used in the +50 ms phase", asym[50]["raw"])

# ======================================================= D. head to head
say("\n== D. Head to head")
step = {}
for key, r, col, lo, hi in (("v2", "ptp_v2", 3, 1, 44), ("med", "ptp_v2", 4, 1, 44), ("asym", "asymmetry", 3, 41, 48)):
    for n in "ab":
        y = np.array(LOGS[r][n].syncs); y = y[(y[:, 0] >= lo) & (y[:, 0] <= hi)]
        step[key, n] = np.abs(np.diff(y[:, col])).mean() / 1e3
    say(f"mean self-reported step, {key}: A={step[key, 'a']:.3f} B={step[key, 'b']:.3f} ms")


def gated_sep(run, limit=GATE_US):
    wa, va, aa, ga = replay_gate(LOGS[run]["a"], limit)
    wb, vb, ab, gb = replay_gate(LOGS[run]["b"], limit)
    return wb - wa, va & vb, aa, ab, np.maximum(ga, gb)


say("\n-- RTT gate, offline replay of logged runs (never run on the boards)")
for limit in (15_000, 10_000, 8_000):
    g, v, aa, ab, age = gated_sep("ptp_v2", limit)
    s = show(f"V2, gate {limit // 1000} ms, rejects {(~aa).sum()}+{(~ab).sum()}, no valid time {(~v).sum()}", g[v])
    if limit == GATE_US:
        S["gate"], sep["gated"] = s, g[v]
        say(f"    longest time on one accepted sync {age[v].max():.0f} s; rejected A rounds {[int(y[0]) for y, k in zip(LOGS['ptp_v2']['a'].syncs, aa) if not k]}, "
            f"B rounds {[int(y[0]) for y, k in zip(LOGS['ptp_v2']['b'].syncs, ab) if not k]}")
        say(f"    logged V2 edges over 5 ms that occur on a rejected round: "
            f"{int(((np.abs(sep['ptp_v2']) > 5000) & (~aa[act['ptp_v2']['a']] | ~ab[act['ptp_v2']['b']])).sum())} of {int((np.abs(sep['ptp_v2']) > 5000).sum())}")
ids = LOGS["holdover"]["a"].id
ages = np.maximum(LOGS["holdover"]["a"].pulses[:, 5], LOGS["holdover"]["b"].pulses[:, 5]) / 1e6
outage = np.flatnonzero(ages > 17)
check = {"V1 until A stopped": ("ptp", np.arange(len(sep["ptp"])) < v1_stop),
         "holdover run, before outage": ("holdover", np.arange(len(ids)) < outage[0]),
         "holdover run, after recovery": ("holdover", np.arange(len(ids)) > outage[-1]),
         "asymmetry run, before delay": ("asymmetry", ra <= 15)}
U, n_check = S["gate"]["worst"], 0
flagged = {lim: int((gated_sep("ptp_v2")[4] > lim).sum()) for lim in (22, 45)}
for label, (r, seg) in check.items():
    g, v, aa, ab, age = gated_sep(r)
    show(f"{label}, as logged", sep[r][seg])
    s = show(f"    gated, no valid time {(seg & ~v).sum()}", g[seg & v])
    say(f"    longest time on one accepted sync {age[seg & v].max():.0f} s")
    U, n_check = max(U, s["worst"]), n_check + s["n"]
    for lim in flagged:
        flagged[lim] += int((age[seg & v] > lim).sum())
say(f"gate check uses {n_check} edges; worst gated separation in any segment U = {U:.2f} ms")
n_all = n_check + S["gate"]["n"]
say(f"edges with at least one node past the sync-age limit, of {n_all} replayed: "
    + ", ".join(f"{k} at {lim} s ({100 * k / n_all:.1f}%)" for lim, k in flagged.items()))
n_est = S["gate"]["n"] + v1_stop
say(f"  ages are exact for the holdover and asymmetry runs; for {n_est} V1 and V2 edges they are overestimated by about 0.2 s or more")
rejected = [y[2] > GATE_US for y in la.syncs if 22 <= y[0] <= 48]
say(f"gate would reject {sum(rejected)} of {len(rejected)} node A rounds with 10 ms or more injected")

col = ("median", "mean", "p95", "worst")
row = lambda lab, rep, k: [lab, rep] + [f"{S[k][c]:.3f}" for c in col] + [f"{S[k]['over']:.1f}%".replace("100.0", "100").replace("0.0%", "0%") if S[k]['over'] in (0, 100) else f"{S[k]['over']:.1f}%"]
two = lambda k: f"{step[k, 'a']:.3f} / {step[k, 'b']:.3f}"
write_table("table6_head_to_head", [
    ["Scheme", "Self-reported offset, A / B", "Median", "Mean", "95th pct.", "Worst", "Over 5 ms"],
    ["Free running", "none", "—", f"+{sB - sA:.2f} ppm", "—", f"{rel[-1] / 1e3:.1f} after {x[-1]} s", "—"],
    row("SNTP", f"{corr['a']['mean']:.3f} / {corr['b']['mean']:.3f}", "sntp"), row("Two-way, median", two("med"), "med"),
    row("Two-way, min delay", two("v2"), "v2"), row("Two-way, min delay, +50 ms one way", two("asym"), "asym"),
    row("Two-way, min delay, 10 ms RTT gate*", "—", "gate")])

# ==================================================== E. holdover, resync
say("\n== E. Holdover")
ha, hb = LOGS["holdover"]["a"], LOGS["holdover"]["b"]
say(f"longest sync age A={ha.pulses[:, 5].max() / 1e6:.0f} s, B={hb.pulses[:, 5].max() / 1e6:.0f} s")
start = {n: int(np.flatnonzero(act["holdover"][n] == act["holdover"][n][800])[0]) for n in "ab"}    # last sync before outage
stop = {n: int(np.flatnonzero(act["holdover"][n] > act["holdover"][n][800])[0]) for n in "ab"}      # first after it
lo, hi = max(start.values()), min(stop.values())
free = (np.arange(len(ids)) >= lo) & (np.arange(len(ids)) < hi) & OK["holdover"]
hs = sep["holdover"]
bad = ids[~OK["holdover"]]
clean_end = int(bad[0] - 1)
w = {n: skew(LOGS["holdover"][n].local[lo:clean_end])[1] for n in "ab"}
say(f"no-sync span: pulses {ids[lo]}-{ids[hi - 1]}, {free.sum()} clean pairs; skew vs pulse A={w['a']:.2f} B={w['b']:.2f}; "
    f"B-A {np.polyfit(ha.local[free] / 1e6, hs[free], 1)[0]:.2f} ppm; worst separation {np.abs(hs[free]).max() / 1e3:.3f} ms")
for n in "ab":
    say(f"{n.upper()} gained {gained[n][0]:.1f} ms on the Pi in {gained[n][1]:.0f} s")
only_b = slice(stop["b"], stop["a"])
say(f"B resynchronized {stop['a'] - stop['b']} edges before A: separation {hs[only_b].mean() / 1e3:.1f} ms")
near = [np.abs(hb.wall - ha.wall[ha.id == i]).min() / 1e3 for i in bad]
dbl = {n: int(np.diff(LOGS["holdover"][n].local).min()) for n in "ab"}
say(f"disturbed pulses {bad[0]}-{bad[-1]}: shortest interval A={dbl['a']} B={dbl['b']} us; worst separation by pulse number "
    f"{np.abs(hs).max() / 1e3:.3f} ms, by nearest edge {max(near):.3f} ms")

say("\n-- Resync interval")
rates = (("B − A, free running", sB - sA), ("Node against pulse", max(w.values())), ("Node against Pi time, fastest run", RATE),
         ("Two nodes drifting in opposite directions at that rate", 2 * RATE))
write_table("table7_resync_interval", [["Rate used", "1 ms budget", "5 ms budget", "10 ms budget"]] + [
    [f"{lab}: {v:.1f} ppm"] + [f"{int(b * 1e3 / v)} s" for b in (1, 5, 10)] for lab, v in rates])
for lab, v in rates:
    say(f"{lab:56s} {v:6.2f} ppm ", [f"{b} ms: {int(b * 1e3 / v)} s" for b in (1, 5, 10)])
say("design model: pair error = U + |r_B*age_B - r_A*age_A|, 0 <= age <= T. U is an empirical allowance (largest gated separation seen), not a bound. Times are rounded down.")
for lab, k in (("same sign (these two boards)", 1), ("opposite signs (untested boards)", 2)):
    say(f"  {lab}: T = ({BUDGET_MS:g} - {U:.2f}) ms / ({k} x {RATE:.1f} ppm) = {(BUDGET_MS - U) * 1e3 / (k * RATE):.1f} s, use {int((BUDGET_MS - U) * 1e3 / (k * RATE))} s; "
        + ", ".join(f"age {a} s -> {U + k * RATE * a / 1e3:.2f} ms" for a in (15, 22, 30, 45)))

say("\n-- Energy (estimate)")
span = []
for n in "ab":
    q = LOGS["ptp_v2"][n].samples
    span.append(np.mean([q[q[:, 0] == i][-1, 5] - q[q[:, 0] == i][0, 2] for i in np.unique(q[:, 0])]) / 1e6)
boot = [LOGS[r][n].ip_ms / 1e3 for r in RUNS for n in "ab" if LOGS[r][n].ip_ms]
say(f"measured: round length {span[0]:.2f} / {span[1]:.2f} s (A/B, V2); power-on to IP address {min(boot):.1f}-{max(boot):.1f} s over {len(boot)} boots")
E_ROUND = 3.3 * 0.100 * 2.0
say(f"assumed: 3.3 V, 100 mA throughout (datasheet Wi-Fi receive, 95-100 mA), 2.0 s per round -> {E_ROUND:.2f} J, with 2.0 s reconnect {2 * E_ROUND:.2f} J")
for t in (15, 30, 45):
    say(f"  every {t:3d} s: {86400 / t:.0f} rounds/day, {86400 / t * E_ROUND / 1e3:.1f} kJ/day, {86400 / t * 2 * E_ROUND / 1e3:.1f} kJ/day if it also reconnects")

(args.results / "summary.txt").write_text("\n".join(_log) + "\n", encoding="utf-8")

lo_h, hi_h = lo, hi      # no-sync span, kept for figure 7
# =============================================================== figures
BLUE, ORANGE, AQUA, INK, MUTED, GRID = "#257de0", "#f47230", "#00b894", "#0b0b0b", "#52514e", "#e1e0d9"
plt.rcParams.update({"font.family": ["Arial", "Liberation Sans", "DejaVu Sans"], "font.size": 8.5, "axes.edgecolor": "#c3c2b7",
    "axes.labelcolor": MUTED, "xtick.color": MUTED, "ytick.color": MUTED, "text.color": INK, "axes.spines.top": False,
    "axes.spines.right": False, "axes.grid": True, "grid.color": GRID, "grid.linewidth": .6, "axes.axisbelow": True,
    "axes.titlesize": 9, "axes.titleweight": "bold", "axes.titlelocation": "left", "legend.frameon": False,
    "legend.fontsize": 8, "lines.linewidth": 1.5, "savefig.dpi": 220})
W = 7.1


def save(fig, name):
    fig.tight_layout(w_pad=2.2)
    fig.savefig(args.plots / name); plt.close(fig)


# 1: free run + skew by run
fig, (a, b) = plt.subplots(1, 2, figsize=(W, 2.65), gridspec_kw={"width_ratios": [1, 1.25]})
def pulse_error(local):
    return (local - local[0] - np.arange(len(local)) * NOMINAL_US) / 1e3


for n, c in zip("ab", (BLUE, ORANGE)):
    e = pulse_error(LOGS["raw"][n].local)
    a.plot(np.arange(len(e)), e, color=c)
    a.annotate(f"Node {n.upper()}", (len(e) - 1, e[-1]), xytext=(-6, 7), textcoords="offset points", ha="right")
a.set(title="Clock error, free running", xlabel="Elapsed pulses (s)", ylabel="Error vs pulse (ms)", ylim=(0, 14.5))
names = ["Baseline", "Warming", "SNTP", "Two-way V1", "Two-way V2", "Holdover", "Asymmetry"]
y = np.arange(len(SKEW_RUNS))[::-1]
for i, (c, mk) in enumerate(((BLUE, "o"), (ORANGE, "s"))):
    b.scatter([by_run[r][i] for r in SKEW_RUNS], y, color=c, marker=mk, s=34, zorder=3, label=f"Node {'AB'[i]}", edgecolor="white", linewidth=.8)
b.axhline(4.5, color=MUTED, lw=.8, ls=(0, (4, 3)))
b.text(0.3, 4.62, "no Wi-Fi in firmware", fontsize=7.5, color=MUTED, va="bottom"); b.text(0.3, 4.38, "Wi-Fi running", fontsize=7.5, color=MUTED, va="top")
b.set(title="Fitted skew, every run", xlabel="Skew vs pulse (ppm)", yticks=y, yticklabels=names, xlim=(0, 22)); b.grid(axis="y", visible=False)
b.legend(loc="lower left", handletextpad=.2)
save(fig, "fig1_free_running.png")

# 2: SNTP
fig, a = plt.subplots(figsize=(W, 2.15))
a.axhspan(-5, 5, color="#f0efec", zorder=0); a.plot(sep["sntp_full"] / 1e3, color=BLUE, drawstyle="steps-post")
a.text(4, 6, "±5 ms", fontsize=7.5, color=MUTED)
a.set(xlabel="Elapsed pulses (s)", ylabel="B − A (ms)", xlim=(0, 626))
save(fig, "fig2_sntp.png")

# 3: V2 min vs median
fig, a = plt.subplots(figsize=(W, 2.25))
a.axhspan(-5, 5, color="#f0efec", zorder=0)
a.plot(sep["median"] / 1e3, color=ORANGE, drawstyle="steps-post", label="Median of 10", lw=1.3)
a.plot(sep["ptp_v2"] / 1e3, color=BLUE, drawstyle="steps-post", label="Minimum delay")
a.set(xlabel="Elapsed pulses (s)", ylabel="B − A (ms)", xlim=(0, 632)); a.legend(loc="lower right", ncol=2)
save(fig, "fig3_v2_filters.png")

# 4: jitter + asymmetry law
fig, (a, b) = plt.subplots(1, 2, figsize=(W, 2.75))
a.scatter(sd[:, 0], sd[:, 1], s=20, color=BLUE, edgecolor="white", linewidth=.5, zorder=3)
x = np.array([0, 140]); a.plot(x, x / 2, color=MUTED, lw=1, ls=(0, (4, 3))); a.text(88, 49, "slope ½", color=MUTED, ha="right")
a.set(title="Jitter: offset spread vs RTT spread", xlabel="RTT SD within round (ms)", ylabel="Offset SD within round (ms)", xlim=(0, 145), ylim=(0, 72))
v = np.array([asym[d]["shift"] for d in ds])
b.plot([0, 52], [0, 26], color=MUTED, lw=1, ls=(0, (4, 3)), label="A/2")
b.errorbar(ds, v, yerr=[v - [asym[d]["q"][0] for d in ds], np.array([asym[d]["q"][1] for d in ds]) - v], fmt="o", color=BLUE, ms=5, lw=1.2, capsize=2, label="Measured (median, IQR)")
b.set(title="Asymmetry: bias vs injected delay", xlabel="One-way delay added, A (ms)", ylabel="Shift in B − A (ms)"); b.legend(loc="upper left")
save(fig, "fig4_jitter_asymmetry.png")

# 5: staged asymmetry
fig, a = plt.subplots(figsize=(W, 2.3))
edges = {d: (la.id[ra >= lo][0] - 1, la.id[ra <= hi][-1]) for d, lo, hi in PHASES}
edges[0] = (0, la.id[ra == 15][-1]); edges[10] = (la.id[ra == 22][0] - 1, edges[10][1])
for i, (d, (lo, hi)) in enumerate(sorted(edges.items(), key=lambda q: q[1][0])):
    a.axvspan(lo, hi, color="#f0efec" if i % 2 else "white", zorder=0)
    a.text((lo + hi) / 2, 29.3, "removed" if d < 0 else (f"+{d} ms" if d else "no delay"), ha="center", fontsize=7.5, color=MUTED)
    if d >= 0: a.plot([lo, hi], [d / 2, d / 2], color=MUTED, lw=1, ls=(0, (4, 3)), label="A/2" if d == 0 else None)
a.plot(sep["asymmetry"] / 1e3, color=BLUE, drawstyle="steps-post", label="B − A, minimum delay")
a.set(xlabel="Elapsed pulses (s)", ylabel="B − A (ms)", xlim=(0, 799), ylim=(-11, 32)); a.legend(loc="lower right", ncol=2)
save(fig, "fig5_asymmetry_run.png")

# 6: distribution of separation
fig, a = plt.subplots(figsize=(W, 2.6))
for key, lab, c, ls in (("sntp_full", "SNTP", ORANGE, "-"), ("median", "Two-way, median", AQUA, "-"), ("ptp_v2", "Two-way, minimum delay", BLUE, "-"), ("gated", "Same, 10 ms RTT gate (replay)", BLUE, (0, (3, 2)))):
    v = np.sort(np.abs(sep[key]) / 1e3); a.plot(np.maximum(v, 1e-3), 100 * (1 - np.arange(len(v)) / len(v)), color=c, ls=ls, drawstyle="steps-post", label=lab)
a.axvline(5, color=MUTED, lw=1); a.text(5.2, 82, "5 ms budget", fontsize=7.5, color=MUTED)
a.set_xscale("log"); a.set(xlabel="|B − A| (ms, log scale)", ylabel="Edges worse than this (%)", xlim=(0.05, 50), ylim=(0, 101))
a.set_xticks([.1, 1, 10]); a.set_xticklabels(["0.1", "1", "10"]); a.legend(loc="lower left")
save(fig, "fig6_distribution.png")

# 7: holdover
lo, hi = lo_h, hi_h
fig, (a, b) = plt.subplots(1, 2, figsize=(W, 2.7))
for n, c in zip("ab", (BLUE, ORANGE)):
    e = pulse_error(LOGS["holdover"][n].local[lo:clean_end])
    a.plot(np.arange(len(e)), e, color=c, label=f"Node {n.upper()} vs pulse")
for n, c, mk in (("a", BLUE, "o"), ("b", ORANGE, "s")):
    a.scatter(gained[n][1], gained[n][0], color=c, marker=mk, s=34, zorder=3, edgecolor="white", linewidth=.8, label=f"Node {n.upper()} vs Pi time")
a.annotate("about 45 ms", (1517, 45.4), xytext=(-8, -3), textcoords="offset points", ha="right", fontsize=8)
a.set(title="Each node after sync stopped", xlabel="Time without sync (s)", ylabel="Accumulated error (ms)", ylim=(0, 50), xlim=(0, 1600)); a.legend(loc="upper left", bbox_to_anchor=(0, .88))
t = ids.astype(float) - 1; v = np.where(OK["holdover"], hs / 1e3, np.nan)
b.plot(t, v, color=BLUE, drawstyle="steps-post"); b.axvspan(lo_h, hi_h, color="#f0efec", zorder=0); b.text(920, -9, "no sync: gap stays under 1 ms", ha="center", fontsize=7.5, color=MUTED)
b.annotate("B resynced, A had not:\n−44.9 ms", (1686, -44.9), xytext=(-10, 8), textcoords="offset points", ha="right", fontsize=8)
b.set(title="Separation between nodes", xlabel="Elapsed pulses (s)", ylabel="B − A (ms)", ylim=(-50, 15))
save(fig, "fig7_holdover.png")
print("\nwrote", args.plots, "and", args.results)
