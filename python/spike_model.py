"""
spike_model.py - the GOLDEN MODEL of the single-channel spike detector.

Every number the FPGA produces is defined here first, in plain integer
Python. The SystemVerilog is written to match this file bit-for-bit, and
the testbenches / dashboard check that it does.

Pipeline (one sample x[n] every 1/24000 s):

  1. NEO energy      psi[n] = x[n]^2 - x[n-1]*x[n+1]            (33-bit signed)
  2. Running mean    acc += psi_u - (acc >> K)      mean = acc >> K
                     psi_u = psi clipped to [0, thr]  (clipping stops spikes
                     from pulling the mean up), and the mean is frozen while
                     the detector is in its refractory lockout.
  3. Threshold       thr = (mean * C_q) >> CQ_FRAC  (C = C_q / 2^CQ_FRAC, from DIP switches)
  4. Detect          psi[n] > thr, not in lockout, after a warm-up period
  5. Lockout         LOCK = 24 samples (1 ms) after each detection
  6. Features        over x[n-PRE .. n+POST-1] (32 samples, 10 before the
                     trigger, 22 after):
                        Vpp   = max - min
                        width = index(min) - index(max)  (samples, SIGNED:
                                + = peak comes first, - = trough comes first)
                        psi10 = max(psi[n .. n+POST-1]) >> PSI_SHIFT, saturated to 10 bits
  7. Classify        nearest centroid:  d_k = sum_i ((f_i - mu_ki)^2 << W_i)
  8. Packet (64 bit) [63:59] channel  [58:35] timestamp  [34:19] Vpp
                     [18:13] width    [12:3] psi10       [2:0]  cluster

UART protocol (921,600 baud, 8N1). Every message ends with an 8-bit sum of
all its previous bytes, so the laptop can re-synchronise after an error:
  0xA5  event   : A5 | packet (8 bytes, MSB first)                     | sum  (10 bytes)
  0xA6  raw     : A6 | first-sample index (3 B) | 16 samples x 2 B     | sum  (37 bytes)
  0xA7  status  : A7 | sample index (3 B) | thr (4 B) | C_q | flags    | sum  (11 bytes)
"""
import json
import os

import numpy as np

# ---------------------------------------------------------------- constants
FS = 24000            # sample rate (Hz)
SCALE = 8192          # Wave_Clus signal (spike peaks ~1.0) -> int16
XW = 16               # sample width
PW = 33               # psi width
K_MEAN = 12           # running-mean time constant 2^12 samples = 171 ms
WARM = 16384          # psi samples before detection is enabled (0.68 s)
LOCK = 24             # refractory lockout, samples (1 ms)
PRE = 10              # feature window: samples before the trigger
POST = 22             # feature window: samples from the trigger onwards
WIN = PRE + POST      # 32
BUF = 64              # circular sample buffer in hardware
CQ_FRAC = 2           # default; train.py stores the value it chose in params (C = C_q / 2^CQ_FRAC)
NK_MAX = 4            # hardware supports up to 4 clusters
TS_BITS = 24
STATUS_EVERY = 6000   # status message every 0.25 s
RAW_BLOCK = 16        # samples per raw message

HDR_EVENT, HDR_RAW, HDR_STATUS, HDR_REPORT = 0xA5, 0xA6, 0xA7, 0xA8
MSG_LEN = {HDR_EVENT: 10, HDR_RAW: 37, HDR_STATUS: 11, HDR_REPORT: 18}
LOAD_BLOCK = 32       # samples per upload message (loader.sv)

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DATA_DIR = os.path.join(ROOT, "data")


# ---------------------------------------------------------------- helpers
def to_int16(v):
    v = int(v) & 0xFFFF
    return v - 0x10000 if v & 0x8000 else v


def load_params(path=None):
    path = path or os.path.join(DATA_DIR, "params.json")
    with open(path) as f:
        return json.load(f)


# ---------------------------------------------------------------- core model
def classify(feat, P):
    """Nearest-centroid with power-of-two feature weights (exact integers)."""
    best_k, best_d = 0, None
    for k in range(P["NK"]):
        d = 0
        for i in range(3):
            diff = feat[i] - P["MU"][k][i]
            d += (diff * diff) << P["WSH"][i]
        if best_d is None or d < best_d:
            best_k, best_d = k, d
    return best_k


def cq_frac(P):
    return P.get("CQ_FRAC", CQ_FRAC) if P else CQ_FRAC


def make_packet(n, vpp, width, psi10, cluster, channel=0):
    return ((channel & 0x1F) << 59) | ((n & 0xFFFFFF) << 35) | ((vpp & 0xFFFF) << 19) \
        | ((width & 0x3F) << 13) | ((psi10 & 0x3FF) << 3) | (cluster & 0x7)


def unpack_packet(p):
    w = (p >> 13) & 0x3F
    return dict(channel=(p >> 59) & 0x1F, ts=(p >> 35) & 0xFFFFFF, vpp=(p >> 19) & 0xFFFF,
                width=w - 64 if w >= 32 else w, psi10=(p >> 3) & 0x3FF, cluster=p & 0x7)


def run_detector(x, c_q, P=None, classify_on=True, record_thr=False, frac=None):
    """Run the exact hardware algorithm over the integer sample stream x.

    x[i] is the sample the board replays at absolute index i (for a looping
    replay pass np.tile(samples, loops)).
    Returns a list of event dicts (n, vpp, width, psi10, cluster, packet).
    """
    x = [int(v) for v in x]
    N = len(x)
    psi_shift = P["PSI_SHIFT"] if P else 16
    frac = cq_frac(P) if frac is None else frac
    acc = 0
    lock = 0
    k_psi = 0
    events = []
    cap_n = None
    cap_pmax = 0
    thr_trace = [] if record_thr else None
    for n in range(1, N - 1):
        psi = x[n] * x[n] - x[n - 1] * x[n + 1]
        mean = acc >> K_MEAN
        thr = (mean * c_q) >> frac
        armed = k_psi >= WARM
        trig = armed and lock == 0 and psi > thr
        if lock == 0:
            psi_u = max(psi, 0)
            if armed and psi_u > thr:
                psi_u = thr
            acc = acc + psi_u - (acc >> K_MEAN)
        if trig:
            lock = LOCK
        elif lock > 0:
            lock -= 1
        k_psi += 1
        if record_thr:
            thr_trace.append(thr)

        # ---- feature capture
        if trig:
            cap_n, cap_pmax = n, psi
        elif cap_n is not None:
            cap_pmax = max(cap_pmax, psi)
        if cap_n is not None and n == cap_n + POST - 1:
            w = x[cap_n - PRE: cap_n + POST]
            vmax = vmin = w[0]
            imax = imin = 0
            for i in range(1, WIN):
                if w[i] > vmax:
                    vmax, imax = w[i], i
                if w[i] < vmin:
                    vmin, imin = w[i], i
            vpp = vmax - vmin
            width = imin - imax                  # signed: + peak first, - trough first
            psi10 = min(cap_pmax >> psi_shift, 1023)
            feat = (vpp, width, psi10)
            cl = classify(feat, P) if (classify_on and P) else 0
            events.append(dict(n=cap_n, vpp=vpp, width=width, psi10=psi10, cluster=cl,
                               packet=make_packet(cap_n, vpp, width, psi10, cl),
                               psi_max=cap_pmax))
            cap_n = None
    if record_thr:
        return events, thr_trace
    return events


# ---------------------------------------------------------------- UART protocol
def _with_sum(body):
    return bytes(body) + bytes([sum(body) & 0xFF])


def encode_event(packet):
    return _with_sum([HDR_EVENT] + list(packet.to_bytes(8, "big")))


def encode_raw(idx0, samples16):
    body = [HDR_RAW] + list((idx0 & 0xFFFFFF).to_bytes(3, "big"))
    for s in samples16:
        body += list((int(s) & 0xFFFF).to_bytes(2, "big"))
    return _with_sum(body)


def encode_status(idx, thr, c_q, flags):
    thr32 = min(max(thr, 0), 0xFFFFFFFF)
    body = [HDR_STATUS] + list((idx & 0xFFFFFF).to_bytes(3, "big")) + \
        list(thr32.to_bytes(4, "big")) + [c_q & 0xFF, flags & 0xFF]
    return _with_sum(body)


class StreamParser:
    """Turns the raw UART byte stream into messages. Bad checksums make it
    drop one byte and look for the next header (self-synchronising)."""

    def __init__(self):
        self.buf = bytearray()
        self.n_ok = 0
        self.n_bad = 0
        self.bytes_in = 0

    def feed(self, data):
        self.buf += data
        self.bytes_in += len(data)
        out = []
        b = self.buf
        i = 0
        while i < len(b):
            h = b[i]
            if h not in MSG_LEN:
                i += 1
                continue
            L = MSG_LEN[h]
            if i + L > len(b):
                break
            msg = b[i:i + L]
            if (sum(msg[:-1]) & 0xFF) != msg[-1]:
                self.n_bad += 1
                i += 1
                continue
            self.n_ok += 1
            out.append(self._decode(bytes(msg)))
            i += L
        del b[:i]
        return out

    @staticmethod
    def _decode(m):
        h = m[0]
        if h == HDR_EVENT:
            p = int.from_bytes(m[1:9], "big")
            d = unpack_packet(p)
            d.update(type="event", packet=p)
            return d
        if h == HDR_RAW:
            idx0 = int.from_bytes(m[1:4], "big")
            s = [to_int16(int.from_bytes(m[4 + 2 * i:6 + 2 * i], "big")) for i in range(RAW_BLOCK)]
            return dict(type="raw", idx0=idx0, samples=s)
        if h == HDR_REPORT:
            return dict(type="report", tag=int.from_bytes(m[1:5], "big"),
                        length=int.from_bytes(m[5:8], "big"), good=int.from_bytes(m[8:10], "big"),
                        bad=int.from_bytes(m[10:12], "big"), dsum=int.from_bytes(m[12:16], "big"),
                        loading=bool(m[16] & 1), after_end=bool(m[16] & 2))
        idx = int.from_bytes(m[1:4], "big")
        thr = int.from_bytes(m[4:8], "big")
        return dict(type="status", idx=idx, thr=thr, c_q=m[8], flags=m[9])


# ---------------------------------------------------------------- uploads (laptop -> FPGA)
def dataset_tag(name):
    """32-bit id of a recording, stored on the board so the laptop knows what is loaded."""
    import zlib
    return zlib.crc32(os.path.basename(str(name)).encode()) & 0xFFFFFFFF


def encode_begin(length):
    return _with_sum([0xC0] + list((length & 0xFFFFFF).to_bytes(3, "big")))


def encode_data(addr, samples16):
    body = [0xC1] + list((addr & 0xFFFFFF).to_bytes(3, "big"))
    for i in range(LOAD_BLOCK):
        v = int(samples16[i]) if i < len(samples16) else 0
        body += list((v & 0xFFFF).to_bytes(2, "big"))
    return _with_sum(body)


def encode_params(P, tag):
    mu = [list(m) for m in P["MU"]] + [[0, 0, 0]] * (NK_MAX - P["NK"])
    body = [0xC2, P["NK"], P.get("CQ_FRAC", CQ_FRAC), P["PSI_SHIFT"]] + list(P["WSH"])
    for m in mu:
        for v in m:
            body += list((int(v) & 0xFFFF).to_bytes(2, "big"))
    body += [int(c) & 0xFF for c in P["C_TABLE"]]
    body += list((tag & 0xFFFFFFFF).to_bytes(4, "big"))
    return _with_sum(body)


def encode_end():
    return _with_sum([0xC3])


def encode_query():
    return _with_sum([0xC4])


def samples_sum(samples16):
    """the sum the FPGA computes over the recording (16-bit words, unsigned, 32-bit total)"""
    return int(np.sum(np.asarray(samples16, np.int64) & 0xFFFF)) & 0xFFFFFFFF


# status flag bits (must match tx_framer.sv)
FLAG_ARMED, FLAG_RAW, FLAG_EV_OVF, FLAG_RAW_OVF = 0x01, 0x02, 0x04, 0x08


# ---------------------------------------------------------------- ground-truth scoring
def match_events(det_n, gt_t, tol):
    """Greedy one-to-one matching of detection times to ground-truth times
    (both sorted). Returns (pairs list of (i_det, j_gt), unmatched det idx)."""
    det_n = np.asarray(det_n)
    gt_t = np.asarray(gt_t)
    used = np.zeros(len(gt_t), bool)
    pairs = []
    fp = []
    for i, n in enumerate(det_n):
        j = np.searchsorted(gt_t, n)
        best, bestd = -1, tol + 1
        for jj in (j - 2, j - 1, j, j + 1):
            if 0 <= jj < len(gt_t) and not used[jj]:
                d = abs(int(gt_t[jj]) - int(n))
                if d <= tol and d < bestd:
                    best, bestd = jj, d
        if best >= 0:
            used[best] = True
            pairs.append((i, best))
        else:
            fp.append(i)
    return pairs, fp


def estimate_offset(det_n, gt_t, search=40):
    """Median (detection time - ground-truth time) over nearest pairs. Wave_Clus
    stores spike onset times, while NEO fires near the peak, so there is a fixed
    lag that we measure instead of guessing."""
    gt_t = np.asarray(gt_t)
    diffs = []
    for n in det_n:
        j = np.searchsorted(gt_t, n)
        cands = [gt_t[jj] for jj in (j - 1, j) if 0 <= jj < len(gt_t)]
        if not cands:
            continue
        d = min((n - c for c in cands), key=abs)
        if abs(d) <= search:
            diffs.append(d)
    return int(np.median(diffs)) if diffs else 0


def score(events, gt_t, gt_cls, gt_ovl, P, t_start, t_end, tol=12):
    """Detection + classification scores against ground truth inside [t_start, t_end)."""
    det = [e for e in events if t_start <= e["n"] < t_end]
    sel = (gt_t >= t_start) & (gt_t < t_end)
    g_t, g_c, g_o = gt_t[sel], gt_cls[sel], gt_ovl[sel]
    pairs, fp = match_events([e["n"] for e in det], g_t, tol)
    n_gt = len(g_t)
    tp = len(pairs)
    res = dict(n_gt=n_gt, n_det=len(det), tp=tp, fp=len(fp), fn=n_gt - tp,
               sensitivity=tp / max(n_gt, 1), precision=tp / max(len(det), 1))
    res["f1"] = 2 * tp / max(n_gt + len(det), 1)
    dur = (t_end - t_start) / FS
    res["fp_per_s"] = len(fp) / max(dur, 1e-9)
    if P and "CLUSTER_TO_NEURON" in P and pairs:
        m = P["CLUSTER_TO_NEURON"]
        ok = [m[det[i]["cluster"]] == int(g_c[j]) for i, j in pairs]
        okn = [o for o, (i, j) in zip(ok, pairs) if not g_o[j]]
        res["class_acc"] = float(np.mean(ok))
        res["class_acc_no_overlap"] = float(np.mean(okn)) if okn else float("nan")
        conf = np.zeros((P["NK"], int(gt_cls.max()) + 1), int)
        for i, j in pairs:
            conf[det[i]["cluster"], int(g_c[j])] += 1
        res["confusion"] = conf.tolist()
    # detection per neuron
    if n_gt:
        matched = np.zeros(n_gt, bool)
        for _, j in pairs:
            matched[j] = True
        res["sens_per_neuron"] = {int(c): float(matched[g_c == c].mean()) for c in np.unique(g_c)}
        if g_o.any():
            res["sens_overlap"] = float(matched[g_o].mean())
            res["sens_no_overlap"] = float(matched[~g_o].mean())
    return res
