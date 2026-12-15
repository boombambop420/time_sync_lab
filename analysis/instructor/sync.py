"""Clock-offset / drift analysis and a PTP-style two-way exchange, for the
time-synchronization lab.

Two uses:
  1. `fit_skew`  : from pairs of (local_time, reference_time) estimate a clock's
                   offset and skew (ppm) by linear regression, and the residual.
  2. `pdv`/`twoway` : given the four timestamps of a PTP-style delay request/
                   response (t1..t4), recover offset and one-way delay, and show
                   how path-delay variation (jitter) corrupts the estimate.

`sim` generates a synthetic run so the whole pipeline can be tested with no
hardware.
"""
import sys, argparse
import numpy as np


# ---- model of a real (imperfect) clock ----
def make_clock(offset_s, skew_ppm, rng, jitter_s=0.0):
    """Return a function mapping true time -> this clock's reading."""
    def clk(true_t):
        n = rng.normal(0, jitter_s, np.shape(true_t)) if jitter_s else 0.0
        return true_t * (1 + skew_ppm * 1e-6) + offset_s + n
    return clk


# ---- 1. offset + skew from paired samples (the NTP/regression view) ----
def fit_skew(local_t, ref_t):
    """local_t ~ (1+skew)*ref_t + offset. Returns offset_s, skew_ppm, resid_rms_s."""
    A = np.vstack([ref_t - ref_t[0], np.ones_like(ref_t)]).T
    (slope, intercept), *_ = np.linalg.lstsq(A, local_t - ref_t, rcond=None)
    skew_ppm = slope * 1e6
    offset_at_start = intercept
    resid = (local_t - ref_t) - (A @ np.array([slope, intercept]))
    return offset_at_start, skew_ppm, float(np.sqrt(np.mean(resid ** 2)))


# ---- 2. PTP-style two-way exchange ----
def twoway(t1, t2, t3, t4):
    """Classic PTP/NTP four-timestamp estimator.
      t1: req sent  (master clock)     t2: req recvd (slave clock)
      t3: resp sent (slave clock)      t4: resp recvd(master clock)
    offset = ((t2 - t1) - (t4 - t3)) / 2     (slave - master)
    delay  = ((t2 - t1) + (t4 - t3)) / 2     (one-way, assumed symmetric)
    """
    offset = ((t2 - t1) - (t4 - t3)) / 2.0
    delay = ((t2 - t1) + (t4 - t3)) / 2.0
    return offset, delay


def simulate_exchange(true_offset, path_mean, path_jitter, n, rng, asym=0.0):
    """Simulate n two-way exchanges. Returns arrays of estimated offset, delay."""
    off_est, del_est = np.empty(n), np.empty(n)
    for i in range(n):
        t1 = 1000.0 + i * 1.0                       # master sends
        d_fwd = max(1e-6, rng.normal(path_mean + asym, path_jitter))
        t2 = t1 + d_fwd + true_offset               # slave receives (its clock)
        t3 = t2 + 0.0005                             # slave turnaround
        d_rev = max(1e-6, rng.normal(path_mean - asym, path_jitter))
        t4 = (t3 - true_offset) + d_rev             # master receives
        off_est[i], del_est[i] = twoway(t1, t2, t3, t4)
    return off_est, del_est


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["sim_skew", "sim_twoway"])
    a = ap.parse_args()
    rng = np.random.default_rng(0)

    if a.mode == "sim_skew":
        # a node clock: +12 ms offset, +35 ppm skew, sampled against a reference
        clk = make_clock(0.012, 35.0, rng, jitter_s=0.0005)
        ref = np.arange(0, 600, 10.0)               # 10 min, every 10 s
        local = clk(ref)
        off, skew, rms = fit_skew(local, ref)
        print(f"recovered offset={off*1e3:.2f} ms  skew={skew:.2f} ppm  "
              f"resid_rms={rms*1e6:.1f} us   (true 12 ms, 35 ppm)")
        # drift over an hour if left uncorrected:
        print(f"uncorrected drift over 1 h at {skew:.1f} ppm = {skew*3600*1e-6*1e3:.1f} ms")
        return

    if a.mode == "sim_twoway":
        for jit in (0.0001, 0.001, 0.005):
            off, dly = simulate_exchange(0.012, path_mean=0.004, path_jitter=jit,
                                         n=200, rng=rng)
            print(f"path jitter {jit*1e3:4.1f} ms: offset est mean "
                  f"{off.mean()*1e3:7.3f} ms (true 12.000), std {off.std()*1e3:5.3f} ms, "
                  f"delay est {dly.mean()*1e3:.3f} ms")
        # asymmetric path: the classic PTP blind spot
        off, dly = simulate_exchange(0.012, 0.004, 0.0002, 200, rng, asym=0.002)
        print(f"asymmetric path (+2 ms fwd): offset est {off.mean()*1e3:.3f} ms "
              f"(true 12.000) -> error = path asymmetry / 2")
        return


if __name__ == "__main__":
    main()
