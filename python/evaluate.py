"""
evaluate.py - dissertation numbers and figures for the single-channel detector.

    python evaluate.py                                   # Python model on the test half
    python evaluate.py --rtl ../sim/run/rtl_events.txt   # what the RTL simulation produced
    python evaluate.py --capture ../logs/capture_XXXX.bin  # what the real board sent

Scores are always against the Wave_Clus ground truth of the TEST half
(the board never saw the training half), with a +-0.5 ms match window.
Writes results/report.txt and figures:
    results/threshold_sweep.png    F1 / sensitivity / false positives vs C (training half)
    results/features.png           feature space coloured by hardware cluster vs true neuron
    results/confusion.png          cluster vs true neuron
    results/trace_example.png      200 ms of signal with detections and ground truth
"""
import argparse
import json
import os

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402

from spike_model import (DATA_DIR, FS, ROOT, StreamParser, load_params, run_detector,  # noqa: E402
                         score, unpack_packet)

OUT = os.path.join(ROOT, "results")
COLS = ["#c8374a", "#2b7fb0", "#c48a00", "#7a4fd6"]


def events_from_packets(packets):
    ev = []
    for p in packets:
        d = unpack_packet(p)
        ev.append(dict(n=d["ts"], vpp=d["vpp"], width=d["width"], psi10=d["psi10"], cluster=d["cluster"]))
    return ev


def events_from_capture(path):
    msgs = StreamParser().feed(open(path, "rb").read())
    ev, T, base = [], None, 0
    for m in msgs:                       # unwrap 24-bit timestamps using message order
        v = m.get("ts", m.get("idx", m.get("idx0")))
        if T is not None and v < (T & 0xFFFFFF) - (1 << 23):
            base += 1 << 24
        T = base + v
        if m["type"] == "event":
            ev.append(dict(n=T, vpp=m["vpp"], width=m["width"], psi10=m["psi10"], cluster=m["cluster"]))
    return ev


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtl")
    ap.add_argument("--capture")
    a = ap.parse_args()
    os.makedirs(OUT, exist_ok=True)
    P = load_params()
    N = P["NUM_SAMPLES"]
    d = np.load(os.path.join(DATA_DIR, "dataset.npz"))
    t0 = int(d["test_start"])
    test = d["x"][t0:t0 + N]
    g = np.load(os.path.join(DATA_DIR, "ground_truth_test.npz"))

    if a.rtl:
        src = f"RTL simulation ({os.path.basename(a.rtl)})"
        ev = events_from_packets(int(l, 16) for l in open(a.rtl) if l.strip())
    elif a.capture:
        src = f"board capture ({os.path.basename(a.capture)})"
        ev = events_from_capture(a.capture)
    else:
        src = "Python golden model"
        ev = run_detector(np.tile(test, 2), P["C_TABLE"][0], P)
    if not ev:
        raise SystemExit("no spike events found")
    lo = max(P["WARM"] + 2, min(e["n"] for e in ev) - 1)
    hi = max(e["n"] for e in ev) - 40
    loops = hi // N + 2
    gt_t = np.concatenate([g["t"][g["t"] < N] + l * N for l in range(loops)])
    gt_c = np.tile(g["cls"][g["t"] < N], loops)
    gt_o = np.tile(g["ovl"][g["t"] < N], loops)
    r = score(ev, gt_t, gt_c, gt_o, P, lo, hi, P["TOL"])

    secs = (hi - lo) / FS
    rate = r["n_det"] / secs
    lines = [
        f"Single-channel spike detector - evaluation ({src})",
        f"recording            : {P['SOURCE']}, test half ({N / FS:.0f} s), scored {secs:.1f} s",
        f"threshold            : C = {P['C_TABLE'][0] / (1 << P.get('CQ_FRAC', 2)):g} (chosen on the training half)",
        f"ground-truth spikes  : {r['n_gt']}",
        f"detections           : {r['n_det']}",
        f"sensitivity          : {100 * r['sensitivity']:.1f} %   (true spikes found)",
        f"precision            : {100 * r['precision']:.1f} %   (detections that are real spikes)",
        f"false detections     : {r['fp']} ({r['fp_per_s']:.2f} per second)",
        f"F1                   : {r['f1']:.3f}",
    ]
    if "sens_per_neuron" in r:
        lines.append("sensitivity / neuron : " + ", ".join(f"n{k}: {100 * v:.1f} %" for k, v in r["sens_per_neuron"].items()))
    if "sens_overlap" in r:
        lines.append(f"overlapping spikes   : {100 * r['sens_overlap']:.1f} % found "
                     f"(non-overlapping {100 * r['sens_no_overlap']:.1f} %)")
    if "class_acc" in r:
        lines.append(f"classification       : {100 * r['class_acc']:.1f} % correct "
                     f"({100 * r['class_acc_no_overlap']:.1f} % on non-overlapping spikes)")
        lines.append(f"cluster -> neuron    : {P['CLUSTER_TO_NEURON']}")
    lines += [f"spike rate           : {rate:.1f} /s",
              f"data rate            : raw 384 kb/s -> events {rate * 64 / 1000:.2f} kb/s "
              f"({100 * (1 - rate * 64 / 384000):.2f} % reduction)"]
    rep = "\n".join(lines)
    print(rep)
    with open(os.path.join(OUT, "report.txt"), "w") as f:
        f.write(rep + "\n")

    # ---------------- figures ----------------
    tr = json.load(open(os.path.join(DATA_DIR, "train_report.json")))
    sw = np.array(tr["sweep"])
    fig, ax = plt.subplots(figsize=(6.5, 3.6))
    sw = sw[np.argsort(sw[:, 0])]
    ax.plot(sw[:, 0], sw[:, 1], label="F1", lw=2)
    ax.plot(sw[:, 0], sw[:, 2], label="sensitivity", lw=1.5)
    ax2 = ax.twinx()
    ax2.plot(sw[:, 0], sw[:, 3], color="grey", ls="--", label="false +/s")
    ax2.set_yscale("symlog", linthresh=1)
    ax.axvline(P["C_TABLE"][0] / (1 << P.get("CQ_FRAC", 2)), color="k", lw=0.8)
    ax.set_xlabel("threshold multiplier C  (thr = C x running mean of psi)")
    ax.set_ylabel("score")
    ax2.set_ylabel("false detections per second")
    ax.legend(loc="lower left")
    ax2.legend(loc="lower right")
    ax.set_title("Threshold sweep on the training half")
    fig.tight_layout()
    fig.savefig(os.path.join(OUT, "threshold_sweep.png"), dpi=150)

    # features
    test_ev = [e for e in ev if lo <= e["n"] < hi]
    from spike_model import match_events
    pairs, _ = match_events([e["n"] for e in test_ev], gt_t[(gt_t >= lo) & (gt_t < hi)], P["TOL"])
    gsel = gt_c[(gt_t >= lo) & (gt_t < hi)]
    true_of = {i: int(gsel[j]) for i, j in pairs}
    F = np.array([[e["vpp"], e["width"], e["psi10"]] for e in test_ev], float)
    jit = np.random.default_rng(0).uniform(-0.3, 0.3, len(F))
    fig, axs = plt.subplots(1, 2, figsize=(10, 4), sharex=True, sharey=True)
    for k in range(P["NK"]):
        m = np.array([e["cluster"] == k for e in test_ev])
        axs[0].scatter(F[m, 0], F[m, 1] + jit[m], s=6, c=COLS[k], label=f"cluster {'ABCD'[k]}")
    for nr in P["NEURONS"]:
        m = np.array([true_of.get(i) == nr for i in range(len(test_ev))])
        k = P["CLUSTER_TO_NEURON"].index(nr) if nr in P["CLUSTER_TO_NEURON"] else 3
        axs[1].scatter(F[m, 0], F[m, 1] + jit[m], s=6, c=COLS[k], label=f"neuron {nr}")
    fp = np.array([i not in true_of for i in range(len(test_ev))])
    axs[1].scatter(F[fp, 0], F[fp, 1], s=14, c="k", marker="x", label="false detection")
    for ax_, t in zip(axs, ["Hardware clusters", "True neuron (Wave_Clus ground truth)"]):
        for k, mu in enumerate(P["MU"]):
            ax_.scatter(mu[0], mu[1], s=120, c=COLS[k], marker="X", edgecolors="k")
        ax_.set_title(t)
        ax_.set_xlabel("Vpp (peak-to-valley, ADC units)")
        ax_.legend(fontsize=7, markerscale=2)
    axs[0].set_ylabel("width = pos(min) - pos(max)  (samples of 41.7 us)")
    fig.tight_layout()
    fig.savefig(os.path.join(OUT, "features.png"), dpi=150)

    if "confusion" in r:
        cm = np.array(r["confusion"])[:, P["NEURONS"][0]:]
        fig, ax = plt.subplots(figsize=(4.2, 3.6))
        ax.imshow(cm, cmap="Blues")
        for i in range(cm.shape[0]):
            for j in range(cm.shape[1]):
                ax.text(j, i, cm[i, j], ha="center", va="center",
                        color="white" if cm[i, j] > cm.max() / 2 else "black")
        ax.set_xticks(range(cm.shape[1]), [f"n{n}" for n in P["NEURONS"]])
        ax.set_yticks(range(cm.shape[0]), [f"cluster {'ABCD'[k]}" for k in range(cm.shape[0])])
        ax.set_xlabel("true neuron")
        ax.set_title("Classification (test half)")
        fig.tight_layout()
        fig.savefig(os.path.join(OUT, "confusion.png"), dpi=150)

    # trace example
    a0 = lo + 2 * FS
    seg = np.arange(a0, a0 + int(0.2 * FS))
    x = test[np.mod(seg, N)]
    fig, ax = plt.subplots(figsize=(10, 3))
    ax.plot((seg - a0) / FS * 1000, x, lw=0.7, color="#0a7a72")
    for e in ev:
        if a0 <= e["n"] < seg[-1]:
            ax.plot((e["n"] - a0) / FS * 1000, x.max() * 1.05, "v", color=COLS[e["cluster"]], ms=7)
    for t, c in zip(gt_t, gt_c):
        if a0 <= t < seg[-1]:
            k = P["CLUSTER_TO_NEURON"].index(int(c)) if int(c) in P["CLUSTER_TO_NEURON"] else 3
            ax.plot((t - a0) / FS * 1000, x.min() * 1.05, "^", color=COLS[k], ms=6, alpha=0.6)
    ax.set_xlabel("time (ms)")
    ax.set_ylabel("ADC units")
    ax.set_title("Detections (top, colour = hardware cluster) vs ground truth (bottom, colour = true neuron)")
    fig.tight_layout()
    fig.savefig(os.path.join(OUT, "trace_example.png"), dpi=150)
    print(f"figures written to {OUT}")


if __name__ == "__main__":
    main()
