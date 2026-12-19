"""
train.py - choose every number the FPGA needs, using ONLY the training half
of the recording, then predict exactly what the board must output.

    python train.py

Steps
  1. Run the bit-exact detector on the TRAIN segment (first 30 s).
  2. Measure the fixed lag between Wave_Clus spike_times (spike onset) and the
     NEO trigger, so detections can be matched to ground truth (+-0.5 ms).
  3. Sweep the threshold multiplier C and keep the one with the best
     detection F1 score.
  4. Pick PSI_SHIFT so psi_max fits the 10-bit packet field.
  5. Per-feature weights (powers of two -> shifts in hardware) = 1 / the
     within-cluster variance of each feature (iterated with step 6).
  6. k-means (k = number of neurons in the file) on the weighted features,
     after trimming the 2 % most extreme values of each feature (overlapping
     spikes). No ground-truth labels are used to find the centres; the labels
     are only used afterwards to name clusters (A = neuron 1, ...) and score.
  7. Write rtl/generated/params.svh  (constants for the SystemVerilog)
           data/params.json           (same constants for Python)
  8. Run the detector on the TEST segment exactly as the board will replay it
     (from reset, looping) and write the expected outputs:
           sim/generated/expected_events.mem + tb_params.svh   (testbench)
           data/expected_events.csv                           (dashboard check)
           data/ground_truth_test.npz                          (dashboard scoring)
"""
import json
import os

import numpy as np
from scipy.optimize import linear_sum_assignment

from spike_model import (DATA_DIR, dataset_tag, FS, K_MEAN, LOCK, NK_MAX, POST, PRE, ROOT, WARM,
                         WIN, classify, estimate_offset, run_detector, score)

GEN_RTL = os.path.join(ROOT, "rtl", "generated")
GEN_SIM = os.path.join(ROOT, "sim", "generated")
TOL = 12            # +-0.5 ms match window
LOOPS = 3           # board replays the test segment in a loop; predict 3 passes
TB_EXTRA = 20000    # testbench runs one full pass + 20000 samples (checks the wrap)
C_FACTORS = [1.0, 0.5, 0.6, 0.7, 0.8, 0.9, 1.1, 1.2, 1.35, 1.5, 1.7, 2.0, 2.5, 3.0, 4.0, 5.0]


def kmeans(z, k, restarts=30, iters=100, seed=1):
    rng = np.random.default_rng(seed)
    best = (None, None, np.inf)
    for _ in range(restarts):
        c = [z[rng.integers(len(z))]]
        for _ in range(1, k):                         # k-means++ seeding
            d2 = np.min(((z[:, None, :] - np.array(c)[None]) ** 2).sum(-1), axis=1)
            c.append(z[rng.choice(len(z), p=d2 / d2.sum())])
        c = np.array(c)
        for _ in range(iters):
            lab = np.argmin(((z[:, None, :] - c[None]) ** 2).sum(-1), axis=1)
            new = np.array([z[lab == j].mean(0) if np.any(lab == j) else c[j] for j in range(k)])
            if np.allclose(new, c):
                break
            c = new
        inertia = ((z - c[lab]) ** 2).sum()
        if inertia < best[2]:
            best = (c, lab, inertia)
    return best[0], best[1]


def main():
    d = np.load(os.path.join(DATA_DIR, "dataset.npz"))
    x, gt_t, gt_cls, gt_ovl = d["x"], d["gt_t"], d["gt_cls"], d["gt_ovl"]
    n_train, t0, n_test = int(d["n_train"]), int(d["test_start"]), int(d["n_test"])
    neurons = sorted(set(gt_cls.tolist()))
    NK = min(len(neurons), NK_MAX)
    xtr = x[:n_train]

    # ---- 1-2: ground-truth lag
    ev0 = run_detector(xtr, 10, None, classify_on=False, frac=0)
    off = estimate_offset([e["n"] for e in ev0], gt_t[gt_t < n_train])
    gt_al = gt_t + off
    print(f"ground-truth lag (NEO trigger - Wave_Clus spike_time): {off} samples")

    # ---- 3: threshold sweep
    warm_end = WARM + 2
    sweep = []
    grid = [(cq, 2) for cq in range(8, 256, 4)] + [(cq, 0) for cq in range(64, 256, 4)]
    for cq, fr in grid:                               # C from 2 to 252
        ev = run_detector(xtr, cq, None, classify_on=False, frac=fr)
        r = score(ev, gt_al, gt_cls, gt_ovl, None, warm_end, n_train - 40, TOL)
        sweep.append((cq / (1 << fr), r["f1"], r["sensitivity"], r["fp_per_s"]))
    c_best, f1_best, se_best, fp_best = max(sweep, key=lambda s: s[1])
    # fixed-point format for C: as many fractional bits as the DIP table allows
    frac = next((f for f in (2, 1, 0) if round(c_best * max(C_FACTORS) * (1 << f)) <= 255), 0)
    cq_best = int(round(c_best * (1 << frac)))
    print(f"best C = {c_best:.2f}  -> C_q={cq_best} with CQ_FRAC={frac}  F1={f1_best:.3f} "
          f"sensitivity={se_best:.3f}  false+/s={fp_best:.2f}")

    # ---- 4: features on training spikes
    ev = run_detector(xtr, cq_best, None, classify_on=False, frac=frac)
    pmax = np.array([e["psi_max"] for e in ev], dtype=np.int64)
    psi_shift = 0
    while np.percentile(pmax, 99.5) / (1 << psi_shift) > 1023:
        psi_shift += 1
    F = np.array([[e["vpp"], e["width"], min(e["psi_max"] >> psi_shift, 1023)] for e in ev], float)

    # ---- 5-6: cluster centres and weights (unsupervised: no ground-truth labels used)
    #  * drop the 2 % most extreme values of each feature first, so that
    #    overlapping spikes (huge Vpp) don't steal a cluster
    #  * weight_i = 1 / (within-cluster variance of feature i), rounded to a power
    #    of two (a shift in hardware); re-cluster with the new weights, repeat
    lo, hi = np.percentile(F, 2, axis=0), np.percentile(F, 98, axis=0)
    keep = np.all((F >= lo) & (F <= hi), axis=1)
    Fk = F[keep]
    var = Fk.var(0)
    for _ in range(6):
        wsh = [int(np.clip(np.round(np.log2(var.max() / v)), 0, 24)) for v in var]
        sc = np.sqrt(np.power(2.0, wsh))
        cent_z, lab = kmeans(Fk * sc, NK)
        mu_f = cent_z / sc
        var = sum(((Fk[lab == k] - mu_f[k]) ** 2).sum(0) for k in range(NK)) / len(Fk)
        var = var + np.array([1.0, 0.25, 1.0])          # quantisation floor
    print(f"PSI_SHIFT={psi_shift}  trimmed {100 * (1 - keep.mean()):.1f} % outliers  "
          f"within-cluster std={np.sqrt(var).round(2).tolist()}  weight shifts={wsh}")
    mu = np.round(mu_f).astype(int)
    mu[:, 0] = np.clip(mu[:, 0], 0, 65535); mu[:, 1] = np.clip(mu[:, 1], -31, 31); mu[:, 2] = np.clip(mu[:, 2], 0, 1023)
    P = dict(NK=NK, MU=mu.tolist(), WSH=wsh, PSI_SHIFT=psi_shift, CQ_FRAC=frac)

    # map clusters -> neurons (Hungarian on the training confusion matrix), reorder
    ev_cl = [dict(e, cluster=classify((e["vpp"], e["width"], min(e["psi_max"] >> psi_shift, 1023)), P)) for e in ev]
    from spike_model import match_events
    sel = gt_al < n_train
    pairs, _ = match_events([e["n"] for e in ev_cl], gt_al[sel], TOL)
    conf = np.zeros((NK, len(neurons)), int)
    for i, j in pairs:
        conf[ev_cl[i]["cluster"], neurons.index(int(gt_cls[sel][j]))] += 1
    rows, cols = linear_sum_assignment(-conf)
    order = [r for _, r in sorted(zip(cols, rows))]          # cluster for neuron 0,1,2...
    order += [k for k in range(NK) if k not in order]
    mu = mu[order]
    P["MU"] = mu.tolist()
    P["CLUSTER_TO_NEURON"] = [neurons[cols[list(rows).index(k)]] if k in rows else -1 for k in order]

    # ---- C table for the DIP switches
    ctab = [int(np.clip(round(cq_best * f), 4, 255)) for f in C_FACTORS]
    P.update(C_TABLE=ctab, CQ_FRAC=frac, GT_OFFSET=off, TOL=TOL, NUM_SAMPLES=n_test, TEST_START=t0, FS=FS,
             K_MEAN=K_MEAN, WARM=WARM, LOCK=LOCK, PRE=PRE, POST=POST, WIN=WIN,
             SOURCE=str(d["source"]), NEURONS=neurons)

    ev_cl = run_detector(xtr, ctab[0], P)             # re-run with the final, re-ordered centres
    tr = score(ev_cl, gt_al, gt_cls, gt_ovl, P, warm_end, n_train - 40, TOL)
    print(f"TRAIN  sensitivity={tr['sensitivity']:.3f} precision={tr['precision']:.3f} "
          f"class-acc={tr.get('class_acc', float('nan')):.3f}")

    # ---- 7: parameter files
    os.makedirs(GEN_RTL, exist_ok=True); os.makedirs(GEN_SIM, exist_ok=True)
    with open(os.path.join(DATA_DIR, "params.json"), "w") as f:
        json.dump(P, f, indent=1)
    write_svh(P)

    # ---- 8: expected board output on the TEST segment
    test = x[t0:t0 + n_test]
    stream = np.tile(test, LOOPS)
    ev_test = run_detector(stream, ctab[0], P)
    # after the first pass the detector state repeats, so pass 2 predicts every later pass
    by_loop = [[(e["n"] - l * n_test, e["packet"] & ((1 << 35) - 1)) for e in ev_test
                if l * n_test <= e["n"] < (l + 1) * n_test] for l in range(LOOPS)]
    P["PERIODIC_FROM_LOOP2"] = bool(LOOPS >= 3 and by_loop[1] == by_loop[2])
    with open(os.path.join(DATA_DIR, "params.json"), "w") as f:
        json.dump(P, f, indent=1)
    print(f"replay output repeats exactly from pass 2 onward: {P['PERIODIC_FROM_LOOP2']}")
    gt_sel = (gt_t >= t0) & (gt_t < t0 + n_test)
    g_t = np.concatenate([gt_al[gt_sel] - t0 + l * n_test for l in range(LOOPS)])
    g_c = np.tile(gt_cls[gt_sel], LOOPS); g_o = np.tile(gt_ovl[gt_sel], LOOPS)
    te = score(ev_test, g_t, g_c, g_o, P, warm_end, n_test - 40, TOL)
    print(f"TEST   sensitivity={te['sensitivity']:.3f} precision={te['precision']:.3f} "
          f"false+/s={te['fp_per_s']:.2f} class-acc={te.get('class_acc', float('nan')):.3f} "
          f"(no-overlap {te.get('class_acc_no_overlap', float('nan')):.3f})")
    np.savez(os.path.join(DATA_DIR, "ground_truth_test.npz"), t=g_t, cls=g_c, ovl=g_o, n_test=n_test)
    with open(os.path.join(DATA_DIR, "expected_events.csv"), "w") as f:
        f.write("n,vpp,width,psi10,cluster,packet_hex\n")
        for e in ev_test:
            f.write(f"{e['n']},{e['vpp']},{e['width']},{e['psi10']},{e['cluster']},{e['packet']:016x}\n")

    n_tb = n_test + TB_EXTRA
    ev_tb = run_detector(stream[:n_tb], ctab[0], P)
    with open(os.path.join(GEN_SIM, "expected_events.mem"), "w") as f:
        for e in ev_tb:
            f.write(f"{e['packet']:016x}\n")
    with open(os.path.join(GEN_SIM, "tb_params.svh"), "w") as f:
        f.write("// generated by train.py\n")
        f.write(f"localparam int TB_NUM_SAMPLES  = {n_tb};\n")
        f.write(f"localparam int TB_NUM_EXPECTED = {len(ev_tb)};\n")
        f.write(f"localparam logic [7:0] TB_C_Q = 8'd{ctab[0]};\n")

    rep = dict(train=tr, test=te, sweep=sweep, params=P)
    with open(os.path.join(DATA_DIR, "train_report.json"), "w") as f:
        json.dump(rep, f, indent=1, default=lambda o: o.tolist() if hasattr(o, "tolist") else str(o))
    print(f"wrote params.svh, params.json, {len(ev_test)} expected events ({LOOPS} passes), "
          f"testbench: {n_tb} samples / {len(ev_tb)} events")


def write_svh(P):
    NK = P["NK"]
    mu = P["MU"] + [[0, 0, 0]] * (NK_MAX - NK)
    def packed(vals, w):      # element 0 in the LSBs: read with VEC[k*w +: w]; negatives as two's complement
        return "{" + ", ".join(f"{w}'h{v & ((1 << w) - 1):0{w // 4}X}" for v in reversed(vals)) + "}"
    lines = [
        "// =====================================================================",
        "// params.svh - GENERATED by python/train.py. Do not edit by hand.",
        f"// source recording: {P['SOURCE']}",
        "// =====================================================================",
        f"localparam int NUM_SAMPLES = {P['NUM_SAMPLES']};      // test samples stored in block RAM",
        f"localparam logic [31:0] TAG = 32'h{dataset_tag(P['SOURCE']):08X};   // identifies this recording on the board",
        f"localparam int ROM_AW      = {max(1, (P['NUM_SAMPLES'] - 1).bit_length())};",
        f"localparam int K_MEAN      = {P['K_MEAN']};       // running mean: 2^K samples",
        f"localparam int WARM        = {P['WARM']};    // samples before detection is armed",
        f"localparam int LOCK        = {P['LOCK']};       // refractory lockout (samples)",
        f"localparam int PRE         = {P['PRE']};       // feature window before trigger",
        f"localparam int POST        = {P['POST']};       // feature window from trigger",
        f"localparam int PSI_SHIFT   = {P['PSI_SHIFT']};",
        f"localparam int CQ_FRAC     = {P['CQ_FRAC']};        // threshold multiplier C = C_q / 2^CQ_FRAC",
        f"localparam int NK          = {NK};        // number of clusters (neurons)",
        f"localparam logic [{NK_MAX * 16 - 1}:0] MU_VPP   = {packed([m[0] for m in mu], 16)};",
        f"localparam logic [{NK_MAX * 16 - 1}:0] MU_WIDTH = {packed([m[1] for m in mu], 16)};   // signed",
        f"localparam logic [{NK_MAX * 16 - 1}:0] MU_PSI   = {packed([m[2] for m in mu], 16)};",
        f"localparam int W_VPP = {P['WSH'][0]}, W_WIDTH = {P['WSH'][1]}, W_PSI = {P['WSH'][2]};   // weights = 2^W",
        "// DIP SW13[3:0] picks the threshold multiplier C = C_q / 2^CQ_FRAC from this table",
        "// (all switches OFF = entry 0 = the value chosen by train.py)",
        f"localparam logic [127:0] C_TABLE = {packed(P['C_TABLE'], 8)};",
        "// C values: " + ", ".join(f"[{i}]={c / (1 << P['CQ_FRAC']):g}" for i, c in enumerate(P["C_TABLE"])),
        "// MU (Vpp, signed width, psi10) per cluster: " + "; ".join(f"{'ABCD'[k]}={tuple(m)}" for k, m in enumerate(P['MU'])),
    ]
    with open(os.path.join(GEN_RTL, "params.svh"), "w") as f:
        f.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
