"""
make_dataset.py - Wave_Clus .mat file  ->  integer samples for the FPGA.

    python make_dataset.py ../data/C_Easy1_noise005.mat
    python make_dataset.py ../data/C_Easy1_noise005.mat --seconds 20

What it does
  * loads 'data', 'spike_times', 'spike_class' (ground truth)
  * scales the signal by 8192 into 16-bit integers (spike peaks ~8192, so
    there is 4x headroom for overlapping spikes)
  * splits the 60 s recording:
        TRAIN = first 30 s  -> used by train.py to choose the threshold
                               and the cluster centres
        TEST  = from 30 s   -> the part stored in the FPGA and replayed,
                               so the board is scored on data it never saw
  * writes
        data/dataset.npz            everything the Python tools need
        rtl/generated/samples.mem   the TEST samples, one 4-digit hex per line
                                    (Vivado puts these into block RAM)
"""
import argparse
import os

import numpy as np
from scipy.io import loadmat

from spike_model import DATA_DIR, FS, ROOT, SCALE

GEN_RTL = os.path.join(ROOT, "rtl", "generated")


def _flat(v):
    """Unwrap MATLAB cell arrays / 1xN matrices into a flat numpy array."""
    a = np.asarray(v)
    while a.dtype == object and a.size == 1:
        a = np.asarray(a.flat[0])
    return a


def load_wave_clus(path):
    try:
        m = loadmat(path)
        data = np.asarray(m["data"], float).ravel()
        st = _flat(m["spike_times"]).astype(float).ravel()
        sc = m["spike_class"]
        cells = [np.asarray(c).astype(float).ravel() for c in np.asarray(sc).ravel()] \
            if np.asarray(sc).dtype == object else [np.asarray(sc, float).ravel()]
        si = float(np.asarray(m.get("samplingInterval", [[1000.0 / FS]])).ravel()[0])
    except NotImplementedError:          # MATLAB v7.3 file -> HDF5
        import h5py
        with h5py.File(path, "r") as f:
            data = np.array(f["data"]).ravel()
            def deref(x):
                x = np.array(x)
                if x.dtype == object or x.dtype.kind == "O" or "ref" in str(x.dtype).lower():
                    return [np.array(f[r]).ravel() for r in x.ravel()]
                return [x.ravel()]
            st = deref(f["spike_times"])[0]
            cells = deref(f["spike_class"])
            si = float(np.array(f["samplingInterval"]).ravel()[0]) if "samplingInterval" in f else 1000.0 / FS
    fs_file = 1000.0 / si if si > 0 else FS
    if abs(fs_file - FS) > 50:
        raise SystemExit(f"File sampling rate is {fs_file:.0f} Hz, the design expects {FS} Hz")
    cls = cells[0].astype(int)
    ovl = cells[1].astype(bool) if len(cells) > 1 and len(cells[1]) == len(cls) else np.zeros(len(cls), bool)
    if len(st) != len(cls):
        raise SystemExit(f"spike_times ({len(st)}) and spike_class ({len(cls)}) differ in length")
    return data, st.astype(np.int64), cls, ovl


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("matfile")
    ap.add_argument("--seconds", type=float, default=20.0,
                    help="seconds of TEST data stored in the FPGA (default 20; 30 max)")
    ap.add_argument("--train-seconds", type=float, default=30.0)
    a = ap.parse_args()

    data, st, cls, ovl = load_wave_clus(a.matfile)
    x = np.clip(np.round(data * SCALE), -32768, 32767).astype(np.int64)
    n_train = int(a.train_seconds * FS)
    n_test = min(int(a.seconds * FS), len(x) - n_train)
    test = x[n_train:n_train + n_test]

    os.makedirs(GEN_RTL, exist_ok=True)
    with open(os.path.join(GEN_RTL, "samples.mem"), "w") as f:
        for v in test:
            f.write(f"{int(v) & 0xFFFF:04x}\n")

    np.savez(os.path.join(DATA_DIR, "dataset.npz"), x=x.astype(np.int16), gt_t=st, gt_cls=cls, gt_ovl=ovl,
             n_train=n_train, test_start=n_train, n_test=n_test,
             source=os.path.basename(a.matfile))
    print(f"source        : {os.path.basename(a.matfile)}")
    print(f"samples       : {len(x)} ({len(x) / FS:.1f} s)  spikes: {len(st)}  neurons: {sorted(set(cls.tolist()))}")
    print(f"overlapping   : {int(ovl.sum())} spikes flagged")
    print(f"signal range  : {x.min()} .. {x.max()}  (int16, scale x{SCALE})")
    print(f"train segment : 0 .. {n_train / FS:.1f} s")
    print(f"test segment  : {n_train / FS:.1f} .. {(n_train + n_test) / FS:.1f} s  -> rtl/generated/samples.mem "
          f"({n_test} samples, {n_test * 16 / 1e6:.2f} Mbit of block RAM)")


if __name__ == "__main__":
    main()
