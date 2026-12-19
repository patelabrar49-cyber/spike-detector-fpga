"""
dashboard.py - live laptop display for the ZCU102 single-channel spike detector.

    python dashboard.py                  # finds the board's USB-UART automatically
    python dashboard.py --port COM7      # or name the port (Device Manager -> Ports,
                                         #  "Silicon Labs Quad CP2108 ... Interface 2")
    python dashboard.py --demo           # no board needed: plays the Python model's
                                         #  output in real time (same bytes, same parser)

Panels
  * raw signal with every hardware detection marked in its neuron colour
  * raster: hardware spikes per neuron vs the ground-truth neurons, last 2 s
  * feature space (Vpp, width, psi_max) with the cluster centres the FPGA uses
  * spike waveforms per neuron (how the neurons are told apart)
  * stats: spike rate, raw vs event data rate, data reduction, detection
    sensitivity, false positives, classification accuracy, and a live check
    that every packet from the board equals the Python model bit-for-bit

Everything received is also saved to logs/capture_<time>.bin, which
check_uart.py and evaluate.py can analyse afterwards.
"""
import argparse
import collections
import os
import queue
import sys
import threading
import time

import numpy as np
import pyqtgraph as pg
from pyqtgraph.Qt import QtCore, QtGui, QtWidgets

import datasets
from spike_model import (dataset_tag, DATA_DIR, FS, HDR_EVENT, POST, PRE, ROOT, STATUS_EVERY, StreamParser,
                         encode_event, encode_raw, encode_status, load_params, run_detector)

BAUD = 921600
COL = dict(bg="#0b1316", panel="#0d171b", grid="#1d2c31", ink="#e3edef", muted="#8fb0b5",
           trace="#7fe0d2", accent="#3fc6b6", good="#5fd68a", bad="#ff6f80",
           c=["#ff6f80", "#5db6e6", "#f0c14f", "#b48cff"])
NAMES = "ABCD"
RING = 1 << 18                       # ~11 s of raw samples kept from the board
WF_PRE, WF_POST = 10, 32            # waveform snippet around each detection
SCORE_LAG = 240                      # score ground truth 10 ms behind the newest data


# =============================================================================
# reference data: recording, expected packets, ground truth
# =============================================================================
class Reference:
    """What the board should be doing. set_name=None: the recording built into the
    bitstream; otherwise a recording prepared in data/sets/ (datasets.py)."""

    def __init__(self, set_name=None):
        self.set_name = set_name
        d = DATA_DIR if set_name is None else datasets.set_dir(set_name)
        need = ["params.json", "expected_events.csv", "ground_truth_test.npz"]
        for f in need:
            if not os.path.exists(os.path.join(d, f)):
                sys.exit(f"missing {f} in {d}: run make_dataset.py and train.py first")
        self.P = load_params(os.path.join(d, "params.json"))
        self.N = N = self.P["NUM_SAMPLES"]
        if set_name is None:
            rom = [int(l, 16) for l in open(os.path.join(ROOT, "rtl", "generated", "samples.mem"))]
            self.rom = np.array([v - 65536 if v >= 32768 else v for v in rom], np.int64)
        else:
            self.rom = np.load(os.path.join(d, "samples.npy")).astype(np.int64)
        self.name = os.path.splitext(self.P["SOURCE"])[0]
        self.tag = dataset_tag(self.P["SOURCE"])
        DATA = d
        self.exp_loop1, self.exp_loop2 = {}, {}
        self.exp_list = []
        for line in open(os.path.join(DATA, "expected_events.csv")).readlines()[1:]:
            n, vpp, w, p, c, _ = line.strip().split(",")
            n, feat = int(n), (int(vpp), int(w), int(p), int(c))
            self.exp_list.append((n, feat))
            if n < N:
                self.exp_loop1[n] = feat
            elif n < 2 * N:
                self.exp_loop2[n - N] = feat
        self.periodic = bool(self.P.get("PERIODIC_FROM_LOOP2"))
        g = np.load(os.path.join(DATA, "ground_truth_test.npz"))
        one = g["t"] < N
        self.gt_t, self.gt_c = g["t"][one].astype(np.int64), g["cls"][one].astype(int)
        self.neurons = self.P.get("NEURONS", sorted(set(self.gt_c.tolist())))

    def expected(self, n):
        """Python-model features for a spike at absolute sample n (None = no spike
        expected there, 'unk' = outside the reference window)."""
        if n < self.N:
            return self.exp_loop1.get(n)
        if n < 2 * self.N or self.periodic:
            return self.exp_loop2.get((n - self.N) % self.N)
        return "unk"

    def gt_between(self, a, b):
        """Ground-truth spikes (abs time, neuron) with a <= t < b, across loops."""
        out_t, out_c = [], []
        if b <= a:
            return np.array([], np.int64), np.array([], int)
        for l in range(max(a, 0) // self.N, (b - 1) // self.N + 1):
            lo = np.searchsorted(self.gt_t, a - l * self.N)
            hi = np.searchsorted(self.gt_t, b - l * self.N)
            out_t.append(self.gt_t[lo:hi] + l * self.N)
            out_c.append(self.gt_c[lo:hi])
        return np.concatenate(out_t), np.concatenate(out_c)


# =============================================================================
# byte sources: real board, demo (Python model), or replay of a capture
# =============================================================================
class SerialSource(threading.Thread):
    def __init__(self, ser, q, log_path):
        super().__init__(daemon=True)
        self.ser, self.q, self.log_path = ser, q, log_path
        self.stop = False
        self.paused = False           # set while an upload uses the port
        self.idle = threading.Event()
        self.error = None
        self.desc = ser.port

    def run(self):
        ser = self.ser
        log = open(self.log_path, "wb") if self.log_path else None
        while not self.stop:
            if self.paused:
                self.idle.set()
                time.sleep(0.02)
                continue
            self.idle.clear()
            try:
                data = ser.read(max(1, ser.in_waiting))
            except Exception as e:                  # noqa: BLE001
                self.error = f"lost the board: {e}"
                break
            if data:
                self.q.put(data)
                if log:
                    log.write(data)
        ser.close()
        if log:
            log.close()


class DemoSource(threading.Thread):
    """Generates exactly the byte stream the FPGA sends, from the Python model."""

    def __init__(self, ref, q, raw=True):
        super().__init__(daemon=True)
        self.ref, self.q, self.raw = ref, q, raw
        self.stop = False
        self.error = None
        self.desc = "DEMO (Python model, no board)"
        P = ref.P
        ev, thr = run_detector(np.tile(ref.rom, 2), P["C_TABLE"][0], P, record_thr=True)
        self.thr = np.array([0] + thr + [0], dtype=np.int64)
        self.ev1 = [e for e in ev if e["n"] < ref.N]
        self.ev2 = [e for e in ev if ref.N <= e["n"] < 2 * ref.N]

    def _events(self, a, b):
        """packets with a <= n + POST < b, loop-periodic after pass 2"""
        from spike_model import make_packet
        out = []
        N = self.ref.N
        for e in self.ev1:
            if a <= e["n"] + POST < b:
                out.append(e["packet"])
        for l in range(max(1, (a - POST) // N), (b // N) + 2):
            for e in self.ev2:
                n = e["n"] + (l - 1) * N
                if a <= n + POST < b and n >= N:
                    out.append(make_packet(n, e["vpp"], e["width"], e["psi10"], e["cluster"]))
        return out

    def run(self):
        P, rom, N = self.ref.P, self.ref.rom, self.ref.N
        t0 = time.perf_counter()
        m = 0
        block = []
        while not self.stop:
            target = int((time.perf_counter() - t0) * FS)
            out = bytearray()
            for p in self._events(m, target):
                out += encode_event(p)
            for i in range(m, target):
                if self.raw:
                    block.append(rom[i % N])
                    if len(block) == 16:
                        out += encode_raw(i - 15, block)
                        block = []
                if (i + 1) % STATUS_EVERY == 0:
                    j = i if i < 2 * N else N + (i - N) % N
                    flags = (1 if i > P["WARM"] else 0) | (2 if self.raw else 0)
                    out += encode_status(i, int(self.thr[min(j, len(self.thr) - 1)]), P["C_TABLE"][0], flags)
            m = max(m, target)
            if out:
                self.q.put(bytes(out))
            time.sleep(0.01)


class ReplaySource(threading.Thread):
    def __init__(self, path, q):
        super().__init__(daemon=True)
        self.q, self.stop, self.error = q, False, None
        self.desc = f"REPLAY {os.path.basename(path)}"
        if path.endswith(".txt"):
            self.data = bytes(int(l, 16) for l in open(path) if l.strip())
        else:
            self.data = open(path, "rb").read()

    def run(self):
        for i in range(0, len(self.data), 600):           # ~60 kB/s
            if self.stop:
                return
            self.q.put(self.data[i:i + 600])
            time.sleep(0.01)


def find_port():
    from serial.tools import list_ports
    ports = list(list_ports.comports())
    for p in ports:                                       # Windows: "... Interface 2 (COMx)"
        text = f"{p.description} {p.interface or ''}"
        if "CP2108" in text and "Interface 2" in text:
            return p.device
    for p in ports:                                       # Linux: ttyUSB2 of the CP2108
        if "CP2108" in f"{p.description} {p.product or ''}" and p.location and p.location.endswith(".2"):
            return p.device
    print("Could not find 'CP2108 ... Interface 2'. Ports found:")
    for p in ports:
        print(f"   {p.device:10s} {p.description}")
    sys.exit("Run again with --port COMx (the Interface 2 port).")


# =============================================================================
# state: everything decoded from the board
# =============================================================================
class State:
    def __init__(self, ref):
        self.ref = ref
        self.reset()

    def reset(self):
        self.T = None                 # newest board sample index (absolute)
        self.ring = np.zeros(RING, np.int64)
        self.ring_idx = np.full(RING, -1, np.int64)
        self.events = collections.deque(maxlen=6000)
        self.matched = set()
        self.status = None
        self.raw_seen = 0.0           # wall time of the last raw block
        self.exact_ok = self.exact_bad = self.exact_skip = 0
        self.first_bad = None
        self.n_scored_det = self.n_fp = self.n_cls_ok = self.n_cls = 0
        self.resets = getattr(self, "resets", -1) + 1
        self.t_first = None           # first sample index seen: score only from here

    def unwrap(self, v):
        if self.T is None:
            return v
        base = self.T & ~0xFFFFFF
        cands = [base + v - (1 << 24), base + v, base + v + (1 << 24)]
        return min(cands, key=lambda c: abs(c - self.T))

    def advance(self, n):
        if self.t_first is None:
            self.t_first = n
        if self.T is None or n > self.T:
            self.T = n

    def score_start(self):
        """ground truth is scored from when this dashboard started listening
        (the board may have been running for a while already)"""
        return max(self.ref.P["WARM"] + 2, (self.t_first or 0) + 2 * self.ref.P["TOL"])

    def handle(self, m):
        P = self.ref.P
        if m["type"] == "status":
            n = self.unwrap(m["idx"])
            if self.T is not None and n < self.T - 2 * FS:          # CPU_RESET pressed
                self.reset()
                n = m["idx"]
            self.status = m
            self.advance(n)
        elif m["type"] == "raw":
            n0 = self.unwrap(m["idx0"])
            if self.T is not None and n0 < self.T - 2 * FS:
                self.reset()
                n0 = m["idx0"]
            for i, s in enumerate(m["samples"]):
                self.ring[(n0 + i) % RING] = s
                self.ring_idx[(n0 + i) % RING] = n0 + i
            self.raw_seen = time.time()
            self.advance(n0 + 15)
        elif m["type"] == "event":
            n = self.unwrap(m["ts"])
            self.advance(n)
            e = dict(n=n, vpp=m["vpp"], width=m["width"], psi10=m["psi10"], cluster=m["cluster"])
            # --- bit-exact check against the Python model
            cq_ok = self.status is None or self.status["c_q"] == P["C_TABLE"][0]
            exp = self.ref.expected(n) if cq_ok else "unk"
            if exp == "unk":
                self.exact_skip += 1
            elif exp == (e["vpp"], e["width"], e["psi10"], e["cluster"]):
                self.exact_ok += 1
            else:
                self.exact_bad += 1
                if self.first_bad is None:
                    self.first_bad = (n, e, exp)
            # --- ground truth
            e["gt"] = None
            if n >= self.score_start():
                tol = P["TOL"]
                gt, gc = self.ref.gt_between(n - tol, n + tol + 1)
                best = None
                for t, c in zip(gt, gc):
                    if t not in self.matched and (best is None or abs(t - n) < abs(best[0] - n)):
                        best = (int(t), int(c))
                self.n_scored_det += 1
                if best:
                    self.matched.add(best[0])
                    e["gt"] = best[1]
                    self.n_cls += 1
                    self.n_cls_ok += int(P["CLUSTER_TO_NEURON"][e["cluster"]] == best[1])
                else:
                    self.n_fp += 1
            self.events.append(e)

    def sample(self, a, b):
        """samples a..b-1: from the board's raw stream if we have them, else the file"""
        idx = np.arange(a, b)
        x = self.ref.rom[np.mod(idx, self.ref.N)].copy()
        have = self.ring_idx[np.mod(idx, RING)] == idx
        x[have] = self.ring[np.mod(idx, RING)][have]
        return x, have.mean() if len(have) else 0.0


# =============================================================================
# window
# =============================================================================
def label(text, size=12, color=COL["muted"], bold=False):
    w = QtWidgets.QLabel(text)
    w.setStyleSheet(f"color:{color}; font-size:{size}px; {'font-weight:600;' if bold else ''}")
    return w


def styled_plot(title):
    p = pg.PlotWidget()
    p.setBackground(COL["panel"])
    p.showGrid(x=True, y=True, alpha=0.15)
    p.setTitle(f"<span style='color:{COL['muted']};font-size:11pt'>{title}</span>")
    for ax in ("left", "bottom"):
        p.getAxis(ax).setPen(COL["grid"])
        p.getAxis(ax).setTextPen(COL["muted"])
    p.setMenuEnabled(False)
    return p


class Tile(QtWidgets.QFrame):
    def __init__(self, caption):
        super().__init__()
        self.setStyleSheet(f"QFrame{{background:{COL['panel']}; border:1px solid {COL['grid']}; border-radius:6px}}")
        v = QtWidgets.QVBoxLayout(self)
        v.setContentsMargins(12, 8, 12, 8)
        v.setSpacing(2)
        self.val = label("–", 22, COL["ink"], True)
        self.val.setStyleSheet(self.val.styleSheet() + "border:none; font-family:Consolas,monospace;")
        self.sub = label("", 11)
        self.sub.setStyleSheet(self.sub.styleSheet() + "border:none;")
        cap = label(caption, 11)
        cap.setStyleSheet(cap.styleSheet() + "border:none;")
        v.addWidget(self.val)
        v.addWidget(cap)
        v.addWidget(self.sub)

    def set(self, val, sub="", color=None):
        self.val.setText(val)
        self.sub.setText(sub)
        c = color or COL["ink"]
        self.val.setStyleSheet(f"color:{c}; font-size:22px; font-weight:600; border:none; font-family:Consolas,monospace;")


class Dashboard(QtWidgets.QWidget):
    def __init__(self, ref, src, q, trace_ms=200):
        super().__init__()
        self.ref, self.src, self.q = ref, src, q
        self.load_msg = None          # text from the upload thread
        self.load_done = None         # set name when an upload has finished
        self.state = State(ref)
        self.parser = StreamParser()
        self.trace_n = int(trace_ms * FS / 1000)
        self.bytes_hist = collections.deque(maxlen=40)
        self.last_stats = 0
        P = ref.P
        NK = P["NK"]
        self.setWindowTitle("ZCU102 single-channel spike detector")
        self.setStyleSheet(f"background:{COL['bg']}; color:{COL['ink']}; font-family:Segoe UI, sans-serif;")
        self.resize(1500, 920)

        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(14, 10, 14, 10)
        root.setSpacing(8)

        # ---- header
        h = QtWidgets.QHBoxLayout()
        t = label("Single-channel neural spike detector  ·  ZCU102 (XCZU9EG)", 20, COL["ink"], True)
        h.addWidget(t)
        h.addStretch(1)
        self.conn = label("", 12)
        h.addWidget(self.conn)
        root.addLayout(h)
        h2 = QtWidgets.QHBoxLayout()
        h2.addWidget(label("Recording:", 12))
        self.set_box = QtWidgets.QComboBox()
        self.set_box.setStyleSheet(f"background:{COL['panel']}; color:{COL['ink']}; padding:3px;")
        self.set_box.setMinimumWidth(230)
        names = datasets.list_sets()
        if ref.set_name is None and ref.name not in names:
            self.set_box.addItem(ref.name + "  (built in)", None)
        for n in names:
            self.set_box.addItem(n, n)
        self.set_box.setCurrentIndex(max(0, self.set_box.findText(ref.name, QtCore.Qt.MatchStartsWith)))
        h2.addWidget(self.set_box)
        self.load_btn = QtWidgets.QPushButton("Load onto board" if isinstance(src, SerialSource) else "Switch")
        self.load_btn.setStyleSheet(f"background:{COL['accent']}; color:#06201d; padding:4px 12px; font-weight:600;")
        self.load_btn.clicked.connect(self.start_load)
        h2.addWidget(self.load_btn)
        self.load_lbl = label("", 12)
        self.load_lbl.setTextFormat(QtCore.Qt.RichText)
        h2.addWidget(self.load_lbl)
        h2.addStretch(1)
        h = h2
        root.addLayout(h)
        self.sub = label("", 12)
        self.sub.setTextFormat(QtCore.Qt.RichText)
        self.conn.setTextFormat(QtCore.Qt.RichText)
        root.addWidget(self.sub)

        grid = QtWidgets.QGridLayout()
        grid.setSpacing(8)
        root.addLayout(grid, 1)

        # ---- trace
        self.p_trace = styled_plot("Raw signal · dots = hardware detections (colour = neuron)")
        self.p_trace.setLabel("bottom", "time (ms, 0 = now)")
        self.c_trace = self.p_trace.plot(pen=pg.mkPen(COL["trace"], width=1.2))
        self.s_trace = pg.ScatterPlotItem(size=9, pen=None)
        self.p_trace.addItem(self.s_trace)
        lim = float(np.percentile(np.abs(ref.rom), 99.95)) * 1.15
        self.p_trace.setYRange(-lim * 0.75, lim)
        self.p_trace.setXRange(-trace_ms, 0, padding=0)
        self.trace_lim = lim
        grid.addWidget(self.p_trace, 0, 0, 1, 2)

        # ---- raster
        self.p_ras = styled_plot("Raster · last 2 s · hardware (top) vs ground truth (bottom)")
        self.p_ras.setLabel("bottom", "time (s, 0 = now)")
        self.p_ras.setXRange(-2, 0, padding=0.01)
        self.p_ras.setYRange(-0.6, 2 * NK - 0.2, padding=0)
        rows = [(2 * NK - 1 - k, f"HW {NAMES[k]}") for k in range(NK)] + \
               [(NK - 1 - j, f"GT n{nr}") for j, nr in enumerate(ref.neurons[:NK])]
        self.p_ras.getAxis("left").setTicks([rows])
        self.p_ras.showGrid(x=True, y=False)
        sep = pg.InfiniteLine(pos=NK - 0.5, angle=0, pen=pg.mkPen(COL["grid"], width=1))
        self.p_ras.addItem(sep)
        self.s_ras = pg.ScatterPlotItem(symbol="|", size=16, pen=None)
        self.p_ras.addItem(self.s_ras)
        grid.addWidget(self.p_ras, 0, 2)

        # ---- feature scatter
        box = QtWidgets.QVBoxLayout()
        self.p_sc = styled_plot("Feature space · crosses = cluster centres stored in the FPGA")
        self.axis_sel = QtWidgets.QComboBox()
        self.axis_sel.addItems(["Vpp vs width", "Vpp vs ψmax", "width vs ψmax"])
        self.axis_sel.setStyleSheet(f"background:{COL['panel']}; color:{COL['ink']}; padding:3px;")
        self.axis_sel.currentIndexChanged.connect(self._axes_changed)
        box.addWidget(self.axis_sel)
        box.addWidget(self.p_sc, 1)
        self.s_sc = pg.ScatterPlotItem(size=5, pen=None)
        self.s_mu = pg.ScatterPlotItem(symbol="x", size=18, pen=pg.mkPen("w", width=1))
        self.p_sc.addItem(self.s_sc)
        self.p_sc.addItem(self.s_mu)
        boxw = QtWidgets.QWidget()
        boxw.setLayout(box)
        grid.addWidget(boxw, 1, 0)

        # ---- waveforms per neuron
        self.wf = pg.GraphicsLayoutWidget()
        self.wf.setBackground(COL["panel"])
        self.wf_plots, self.wf_curves, self.wf_mean, self.wf_title = [], [], [], []
        tx = (np.arange(-WF_PRE, WF_POST) / FS) * 1000
        self.wf_t = tx
        for k in range(NK):
            p = self.wf.addPlot(row=0, col=k)
            p.setTitle(f"<span style='color:{COL['c'][k]}'>neuron {NAMES[k]}</span>")
            p.showGrid(x=True, y=True, alpha=0.15)
            p.getAxis("bottom").setTextPen(COL["muted"])
            p.getAxis("left").setTextPen(COL["muted"])
            p.setLabel("bottom", "ms")
            p.setYRange(-lim * 0.75, lim)
            p.setMenuEnabled(False)
            p.setMouseEnabled(x=False, y=False)
            p.hideButtons()
            col = QtGui.QColor(COL["c"][k])
            col.setAlpha(55)
            cs = [p.plot(pen=pg.mkPen(col, width=1)) for _ in range(30)]
            self.wf_curves.append(cs)
            self.wf_mean.append(p.plot(pen=pg.mkPen(COL["c"][k], width=3)))
            self.wf_plots.append(p)
        wfbox = QtWidgets.QVBoxLayout()
        wfbox.addWidget(label("Spike waveforms per neuron · last 30 + average (this is how the neurons differ)", 12))
        wfbox.addWidget(self.wf, 1)
        wfw = QtWidgets.QWidget()
        wfw.setLayout(wfbox)
        grid.addWidget(wfw, 1, 1, 1, 2)
        grid.setColumnStretch(0, 3)
        grid.setColumnStretch(1, 2)
        grid.setColumnStretch(2, 3)
        grid.setRowStretch(0, 1)
        grid.setRowStretch(1, 1)

        # ---- stats tiles
        tiles = QtWidgets.QGridLayout()
        tiles.setSpacing(8)
        names = [("rate", "spikes / s (hardware)"),
                 ("raw", "raw data rate (24 kHz × 16 bit)"),
                 ("evr", "spike-event data rate (64 bit each)"),
                 ("red", "data reduction"),
                 ("sens", "detection sensitivity vs ground truth"),
                 ("fp", "false detections"),
                 ("acc", "neuron classification accuracy"),
                 ("exact", "board = Python model (bit-exact)")]
        self.tiles = {}
        for i, (k, cap) in enumerate(names):
            self.tiles[k] = Tile(cap)
            tiles.addWidget(self.tiles[k], 0, i)
        root.addLayout(tiles)
        self.legend = label("", 12)
        self.legend.setTextFormat(QtCore.Qt.RichText)
        root.addWidget(self.legend)
        self._axes_changed(0)

        self.timer = QtCore.QTimer()
        self.timer.timeout.connect(self.tick)
        self.timer.start(33)

    # ------------------------------------------------------------------ helpers
    def _feat_xy(self, e, mode):
        jit = (hash((e["n"], 1)) % 1000 / 1000 - 0.5) * 0.6
        if mode == 0:
            return e["vpp"], e["width"] + jit
        if mode == 1:
            return e["vpp"], e["psi10"]
        return e["width"] + jit, e["psi10"]

    def _axes_changed(self, mode):
        mu = self.ref.P["MU"]
        wl = "width (+ peak first, − trough first)"
        lab = [("Vpp (peak-to-valley)", wl), ("Vpp (peak-to-valley)", "ψmax (10-bit)"),
               (wl, "ψmax (10-bit)")][mode]
        self.p_sc.setLabel("bottom", lab[0])
        self.p_sc.setLabel("left", lab[1])
        pts = [(m[0], m[1]) if mode == 0 else (m[0], m[2]) if mode == 1 else (m[1], m[2]) for m in mu]
        self.s_mu.setData([p[0] for p in pts], [p[1] for p in pts],
                          brush=[pg.mkBrush(COL["c"][k]) for k in range(len(pts))],
                          pen=[pg.mkPen(COL["c"][k], width=3) for k in range(len(pts))])
        self.p_sc.enableAutoRange()

    # ------------------------------------------------------------------ main loop
    # ------------------------------------------------------------------ dataset switching
    def start_load(self):
        name = self.set_box.currentData()
        if name is None or (name == self.ref.set_name):
            return
        self.load_btn.setEnabled(False)
        self.set_box.setEnabled(False)
        if not isinstance(self.src, SerialSource):          # demo: no board, just switch
            self.load_done = name
            return
        threading.Thread(target=self._upload, args=(name,), daemon=True).start()

    def _upload(self, name):
        src = self.src
        try:
            src.paused = True
            src.idle.wait(1.0)
            self.load_msg = f"uploading {name} ..."
            D_prog = lambda f: setattr(self, "load_msg", f"uploading {name}: {100 * f:3.0f} %")
            datasets.upload(src.ser, name, progress=D_prog, log=lambda t: None)
            self.load_done = name
        except Exception as e:                               # noqa: BLE001
            self.load_msg = f"<span style='color:{COL['bad']}'>upload failed: {e}</span>"
            self.load_done = False
        finally:
            src.paused = False

    def switch_reference(self, ref):
        self.ref = ref
        self.state = State(ref)
        self.parser = StreamParser()
        while not self.q.empty():
            self.q.get_nowait()
        if isinstance(self.src, DemoSource):
            self.src.stop = True
            self.src = DemoSource(ref, self.q, raw=self.src.raw)
            self.src.start()
        lim = float(np.percentile(np.abs(ref.rom), 99.95)) * 1.15
        self.trace_lim = lim
        self.p_trace.setYRange(-lim * 0.75, lim)
        for p in self.wf_plots:
            p.setYRange(-lim * 0.75, lim)
        self._axes_changed(self.axis_sel.currentIndex())
        self.p_ras.getAxis("left").setTicks([[(2 * ref.P["NK"] - 1 - k, f"HW {NAMES[k]}") for k in range(ref.P["NK"])] +
                                             [(ref.P["NK"] - 1 - j, f"GT n{nr}") for j, nr in enumerate(ref.neurons[:ref.P["NK"]])]])

    def tick(self):
        if self.load_msg:
            self.load_lbl.setText(self.load_msg)
        if self.load_done is not None:
            name, self.load_done = self.load_done, None
            if name:
                self.switch_reference(Reference(name))
                self.load_msg = f"<span style='color:{COL['good']}'>{name} loaded, board restarted</span>"
                self.load_lbl.setText(self.load_msg)
            self.load_btn.setEnabled(True)
            self.set_box.setEnabled(True)
        if isinstance(self.src, SerialSource) and self.src.paused:
            return
        got = 0
        while True:
            try:
                data = self.q.get_nowait()
            except queue.Empty:
                break
            got += len(data)
            for m in self.parser.feed(data):
                self.state.handle(m)
        self.bytes_hist.append((time.time(), got))
        S = self.state
        if self.src.error:
            self.conn.setText(f"<span style='color:{COL['bad']}'>● {self.src.error}</span>")
            return
        if S.T is None:
            self.conn.setText(f"<span style='color:{COL['c'][2]}'>● waiting for data on {self.src.desc} …</span>")
            return
        self._draw_trace()
        self._draw_raster()
        self._draw_scatter_wf()
        if time.time() - self.last_stats > 0.5:
            self.last_stats = time.time()
            self._stats()

    def _draw_trace(self):
        S = self.state
        end = S.T - 30                       # wait for detections near the edge to arrive
        a = end - self.trace_n
        x, frac = S.sample(a, end)
        t = (np.arange(a, end) - end) / FS * 1000
        self.c_trace.setData(t, x)
        evs = [e for e in S.events if a <= e["n"] < end]
        self.s_trace.setData([(e["n"] - end) / FS * 1000 for e in evs],
                             [self.trace_lim * 0.9] * len(evs),
                             brush=[pg.mkBrush(COL["c"][e["cluster"] % 4]) for e in evs])
        self._trace_src = frac

    def _draw_raster(self):
        S, NK = self.state, self.ref.P["NK"]
        end = S.T
        a = end - 2 * FS
        xs, ys, br = [], [], []
        for e in S.events:
            if a <= e["n"] < end:
                xs.append((e["n"] - end) / FS)
                ys.append(2 * NK - 1 - e["cluster"])
                br.append(pg.mkBrush(COL["c"][e["cluster"] % 4]))
        gt, gc = self.ref.gt_between(max(a, 0), end - SCORE_LAG)
        n2k = {nr: P_k for P_k, nr in enumerate(self.ref.P["CLUSTER_TO_NEURON"])}
        for t, c in zip(gt, gc):
            k = n2k.get(int(c), 0)
            col = QtGui.QColor(COL["c"][k % 4])
            col.setAlpha(150)
            xs.append((t - end) / FS)
            ys.append(NK - 1 - self.ref.neurons.index(int(c)) if int(c) in self.ref.neurons else 0)
            br.append(pg.mkBrush(col))
        self.s_ras.setData(xs, ys, brush=br)

    def _draw_scatter_wf(self):
        S = self.state
        mode = self.axis_sel.currentIndex()
        evs = list(S.events)[-900:]
        pts = [self._feat_xy(e, mode) for e in evs]
        self.s_sc.setData([p[0] for p in pts], [p[1] for p in pts],
                          brush=[pg.mkBrush(COL["c"][e["cluster"] % 4] + "b0") for e in evs])
        NK = self.ref.P["NK"]
        for k in range(NK):
            ek = [e for e in evs if e["cluster"] == k and e["n"] + WF_POST < S.T][-30:]
            snips = []
            for i, e in enumerate(ek):
                x, _ = S.sample(e["n"] - WF_PRE, e["n"] + WF_POST)
                snips.append(x)
            for i, c in enumerate(self.wf_curves[k]):
                if i < len(snips):
                    c.setData(self.wf_t, snips[i])
                else:
                    c.setData([], [])
            if snips:
                self.wf_mean[k].setData(self.wf_t, np.mean(snips, 0))

    def _stats(self):
        S, P, ref = self.state, self.ref.P, self.ref
        T = S.T
        win = 5 * FS
        recent = [e for e in S.events if T - win <= e["n"] < T]
        dur = min(win, max(T - P["WARM"], 1)) / FS
        rate = len(recent) / dur if T > P["WARM"] else 0.0
        raw_bps = FS * 16
        ev_bps = rate * 64
        self.tiles["rate"].set(f"{rate:5.1f}")
        self.tiles["raw"].set("384 kb/s", "what a raw stream would need")
        self.tiles["evr"].set(f"{ev_bps / 1000:.2f} kb/s", "what the board actually needs")
        self.tiles["red"].set(f"{100 * (1 - ev_bps / raw_bps):.2f} %", "")
        # ground truth
        s0 = S.score_start()
        g_end = T - SCORE_LAG
        gt, _ = ref.gt_between(s0, g_end)
        n_gt = len(gt)
        tp = sum(1 for t in S.matched if s0 <= t < g_end)
        armed_s = max(g_end - s0, 1) / FS
        if n_gt:
            sens = tp / n_gt
            self.tiles["sens"].set(f"{100 * sens:.1f} %", f"{tp} of {n_gt} true spikes found",
                                   COL["good"] if sens > 0.9 else None)
        self.tiles["fp"].set(f"{S.n_fp / armed_s:.2f} /s", f"{S.n_fp} of {S.n_scored_det} detections")
        if S.n_cls:
            acc = S.n_cls_ok / S.n_cls
            self.tiles["acc"].set(f"{100 * acc:.1f} %", f"{S.n_cls_ok} of {S.n_cls} spikes labelled correctly",
                                  COL["good"] if acc > 0.9 else None)
        chk = S.exact_ok + S.exact_bad
        if chk:
            good = S.exact_bad == 0
            self.tiles["exact"].set(f"{S.exact_ok}/{chk}", "every packet identical ✓" if good else
                                    f"{S.exact_bad} differ! first at sample {S.first_bad[0]}",
                                    COL["good"] if good else COL["bad"])
        elif S.exact_skip:
            self.tiles["exact"].set("paused", "set DIP SW13[3:0] = 0000 to check")
        # per-neuron rates
        parts = []
        for k in range(P["NK"]):
            r = sum(1 for e in recent if e["cluster"] == k) / dur if T > P["WARM"] else 0
            parts.append(f"<span style='color:{COL['c'][k]}'>■ neuron {NAMES[k]} {r:4.1f} Hz</span>")
        self.legend.setText("&nbsp;&nbsp;&nbsp;".join(parts) +
                            f"&nbsp;&nbsp;&nbsp;<span style='color:{COL['muted']}'>neuron A↔ground-truth n"
                            f"{P['CLUSTER_TO_NEURON'][0]}, B↔n{P['CLUSTER_TO_NEURON'][1] if P['NK'] > 1 else '-'}"
                            f"{', C↔n' + str(P['CLUSTER_TO_NEURON'][2]) if P['NK'] > 2 else ''}"
                            f" (mapping learned on the training half)</span>")
        # header
        st = S.status
        now = time.time()
        bps = sum(b for t, b in self.bytes_hist if now - t < 1.0)
        mode = "RAW + EVENTS" if (st and st["flags"] & 2) else "EVENTS ONLY"
        armed = "armed" if (st and st["flags"] & 1) else "warming up"
        ovf = "  <span style='color:%s'>OVERFLOW</span>" % COL["bad"] if (st and st["flags"] & 0x0C) else ""
        c_txt = f"C = {st['c_q'] / (1 << P.get('CQ_FRAC', 2)):g}" if st else "C = ?"
        if st and st["c_q"] != P["C_TABLE"][0]:
            c_txt += " (not the trained value)"
        loop = T // ref.N + 1
        secs = T / FS
        self.conn.setText(
            f"<span style='color:{COL['good']}'>●</span> {self.src.desc} &nbsp;|&nbsp; {mode} &nbsp;|&nbsp; "
            f"{c_txt} &nbsp;|&nbsp; {armed} &nbsp;|&nbsp; link {bps / 1000:.1f} kB/s, "
            f"{self.parser.n_bad} checksum errors{ovf}")
        src = "board raw stream" if getattr(self, "_trace_src", 0) > 0.5 else \
            "recording file (board sends events only; DIP SW13[7] ON for raw)"
        self.sub.setText(
            f"recording: {P['SOURCE']} (test half, {ref.N / FS:.0f} s, looping) &nbsp;·&nbsp; board time "
            f"{int(secs // 60):02d}:{secs % 60:04.1f} (pass {loop}) &nbsp;·&nbsp; trace source: {src}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port")
    ap.add_argument("--demo", action="store_true", help="no board: use the Python model")
    ap.add_argument("--demo-events-only", action="store_true")
    ap.add_argument("--replay", help="replay a capture (.bin) or sim/run/uart_bytes.txt")
    ap.add_argument("--no-log", action="store_true")
    ap.add_argument("--trace-ms", type=int, default=200)
    ap.add_argument("--screenshot", help="save a PNG after --after seconds and exit")
    ap.add_argument("--after", type=float, default=8)
    a = ap.parse_args()

    pg.setConfigOptions(antialias=True)
    app = QtWidgets.QApplication(sys.argv)
    print("loading reference data ...")
    ser = None
    ref = None
    if not (a.demo or a.demo_events_only or a.replay):
        import serial
        port = a.port or find_port()
        ser = serial.Serial(port, BAUD, timeout=0.02)
        rep = datasets.query(ser)
        if rep is None:
            print("board did not answer a query (bitstream without uploads?) - assuming the built-in recording")
        elif rep["tag"] != Reference().tag:
            name = datasets.find_set_by_tag(rep["tag"])
            if name:
                print(f"board holds {name}")
                ref = Reference(name)
            else:
                print(f"board holds an unknown recording (tag {rep['tag']:08x}); bit-exact check will fail")
    if ref is None:
        ref = Reference()
    q = queue.Queue()
    if a.demo or a.demo_events_only:
        src = DemoSource(ref, q, raw=not a.demo_events_only)
    elif a.replay:
        src = ReplaySource(a.replay, q)
    else:
        log = None
        if not a.no_log:
            os.makedirs(os.path.join(ROOT, "logs"), exist_ok=True)
            log = os.path.join(ROOT, "logs", time.strftime("capture_%Y%m%d_%H%M%S.bin"))
            print(f"saving everything received to {log}")
        src = SerialSource(ser, q, log)
        src.desc = f"{ser.port} @ {BAUD}"
    src.start()
    w = Dashboard(ref, src, q, a.trace_ms)
    w.show()
    if a.screenshot:
        def snap():
            w.grab().save(a.screenshot)
            print("saved", a.screenshot)
            app.quit()
        QtCore.QTimer.singleShot(int(a.after * 1000), snap)
    code = app.exec_() if hasattr(app, "exec_") else app.exec()
    w.src.stop = True
    time.sleep(0.1)
    sys.exit(code)


if __name__ == "__main__":
    main()
