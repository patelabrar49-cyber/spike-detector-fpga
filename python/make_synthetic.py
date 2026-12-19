"""
make_synthetic.py - writes a STAND-IN recording in the same .mat layout as the
Wave_Clus simulated files (data, spike_times, spike_class, samplingInterval).

Only for testing the tool chain before the real file is available. The real
C_Easy1_noise005.mat should be used for every result you report.

    python make_synthetic.py            -> data/synthetic_wave_clus.mat
"""
import os
import numpy as np
from scipy.io import savemat

from spike_model import DATA_DIR

FS = 24000
DUR = 60.0
NOISE = 0.05


def template(kind, L=64, peak=20):
    t = np.arange(L, dtype=float)
    if kind == 0:   # tall, medium width
        return 1.00 * np.exp(-((t - peak) / 2.0) ** 2) - 0.40 * np.exp(-((t - peak - 9) / 4.0) ** 2)
    if kind == 1:   # sharp, narrow, deep trough
        return 0.80 * np.exp(-((t - peak) / 1.2) ** 2) - 0.55 * np.exp(-((t - peak - 4) / 2.0) ** 2)
    return 0.65 * np.exp(-((t - peak) / 3.0) ** 2) - 0.22 * np.exp(-((t - peak - 15) / 5.5) ** 2)


def main():
    rng = np.random.default_rng(7)
    N = int(DUR * FS)
    noise = rng.normal(0, 1, N + 4)
    noise = np.convolve(noise, np.ones(3) / 3, mode="same")[:N]
    data = noise / noise.std() * NOISE
    times, classes = [], []
    for k in range(3):
        t = 100
        while True:
            t += int(rng.exponential(FS / 20)) + 48          # 20 Hz, 2 ms refractory
            if t >= N - 100:
                break
            amp = rng.uniform(0.9, 1.1)
            data[t:t + 64] += amp * template(k)
            times.append(t + 1)                               # MATLAB 1-based onset
            classes.append(k + 1)
    order = np.argsort(times)
    times = np.array(times)[order].astype(float)
    classes = np.array(classes)[order].astype(float)
    ovl = np.zeros_like(times)
    ovl[1:] = np.diff(times) < 48
    ovl[:-1] = np.maximum(ovl[:-1], np.diff(times) < 48)
    st = np.empty((1, 1), dtype=object); st[0, 0] = times[None, :]
    sc = np.empty((1, 2), dtype=object); sc[0, 0] = classes[None, :]; sc[0, 1] = ovl[None, :]
    os.makedirs(DATA_DIR, exist_ok=True)
    out = os.path.join(DATA_DIR, "synthetic_wave_clus.mat")
    savemat(out, dict(data=data[None, :], spike_times=st, spike_class=sc,
                      samplingInterval=np.array([[1000.0 / FS]]), startData=0, chan=1))
    print(f"wrote {out}: {N} samples, {len(times)} spikes")


if __name__ == "__main__":
    main()
