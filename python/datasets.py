"""
datasets.py - prepare Wave_Clus recordings for the board and upload them.

A prepared recording ("set") lives in data/sets/<name>/ and holds everything
the board and the dashboard need, so switching is just an upload:
    samples.npy           test half (30-50 s), int16, what goes into block RAM
    params.json           trained settings (threshold table, centres, weights)
    expected_events.csv   what the board must send (dashboard bit-exact check)
    ground_truth_test.npz true spike times + neurons (dashboard scoring)

Preparing runs make_dataset.py + train.py in a temporary folder, so the files
built into the bitstream (rtl/generated/, data/) are never touched.

Upload protocol: see rtl/loader.sv. About 11 s per recording at 921,600 baud.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

import numpy as np

from spike_model import (DATA_DIR, LOAD_BLOCK, ROOT, StreamParser, dataset_tag, encode_begin,
                         encode_data, encode_end, encode_params, encode_query, samples_sum)

HERE = os.path.dirname(os.path.abspath(__file__))
SETS_DIR = os.path.join(DATA_DIR, "sets")
SIM_DIR = os.path.join(ROOT, "Simulator")
SET_FILES = ["samples.npy", "params.json", "expected_events.csv", "ground_truth_test.npz"]


# ------------------------------------------------------------------ prepared sets
def set_dir(name):
    return os.path.join(SETS_DIR, os.path.splitext(os.path.basename(name))[0])


def list_sets():
    """names of the prepared recordings, sorted"""
    if not os.path.isdir(SETS_DIR):
        return []
    return sorted(d for d in os.listdir(SETS_DIR)
                  if all(os.path.exists(os.path.join(SETS_DIR, d, f)) for f in SET_FILES))


def list_recordings():
    """Wave_Clus .mat files available in Simulator/"""
    if not os.path.isdir(SIM_DIR):
        return []
    return sorted(f for f in os.listdir(SIM_DIR) if f.startswith("C_") and f.endswith(".mat"))


def prepare(mat_path, log=print):
    """make_dataset + train for one recording, in a temporary copy of the project"""
    name = os.path.splitext(os.path.basename(mat_path))[0]
    out = set_dir(name)
    with tempfile.TemporaryDirectory() as tmp:
        py = os.path.join(tmp, "python")
        os.makedirs(py)
        for f in os.listdir(HERE):
            if f.endswith(".py"):
                shutil.copy(os.path.join(HERE, f), py)
        for d in ("data", os.path.join("rtl", "generated"), os.path.join("sim", "generated")):
            os.makedirs(os.path.join(tmp, d))
        for script, args in (("make_dataset.py", [os.path.abspath(mat_path)]), ("train.py", [])):
            log(f"{name}: {script} ...")
            r = subprocess.run([sys.executable, script] + args, cwd=py, capture_output=True, text=True)
            if r.returncode:
                raise RuntimeError(f"{script} failed for {name}:\n{r.stdout[-1500:]}\n{r.stderr[-1500:]}")
        os.makedirs(out, exist_ok=True)
        rom = [int(l, 16) for l in open(os.path.join(tmp, "rtl", "generated", "samples.mem"))]
        np.save(os.path.join(out, "samples.npy"), np.array([v - 65536 if v >= 32768 else v for v in rom], np.int16))
        for f in ("params.json", "expected_events.csv", "ground_truth_test.npz"):
            shutil.copy(os.path.join(tmp, "data", f), out)
    log(f"{name}: ready")
    return out


def prepare_all(log=print, force=False):
    done = []
    for f in list_recordings():
        name = os.path.splitext(f)[0]
        if force or name not in list_sets():
            prepare(os.path.join(SIM_DIR, f), log)
        done.append(name)
    return done


def load_set(name):
    """(samples int16 array, params dict, tag) of a prepared recording"""
    d = set_dir(name)
    P = json.load(open(os.path.join(d, "params.json")))
    return np.load(os.path.join(d, "samples.npy")), P, dataset_tag(P["SOURCE"])


def builtin_tag():
    """tag of the recording built into the bitstream (rtl/generated/params.svh)"""
    P = json.load(open(os.path.join(DATA_DIR, "params.json")))
    return dataset_tag(P["SOURCE"])


def find_set_by_tag(tag):
    for name in list_sets():
        P = json.load(open(os.path.join(set_dir(name), "params.json")))
        if dataset_tag(P["SOURCE"]) == tag:
            return name
    return None


# ------------------------------------------------------------------ talking to the board
def _wait_report(ser, timeout, want_end):
    p = StreamParser()
    t_end = time.time() + timeout
    while time.time() < t_end:
        data = ser.read(max(1, ser.in_waiting))
        for m in p.feed(data):
            if m["type"] == "report" and (m["after_end"] or not want_end):
                return m
    return None


def query(ser, timeout=1.0):
    """ask the board what it holds; None = no answer (old bitstream without the loader)"""
    ser.reset_input_buffer()
    ser.write(encode_query())
    return _wait_report(ser, timeout, want_end=False)


def upload(ser, name, progress=None, retries=3, log=print):
    """send a prepared recording + its settings to the board, check it arrived exactly"""
    x, P, tag = load_set(name)
    n = len(x)
    want_sum = samples_sum(x)
    nblk = (n + LOAD_BLOCK - 1) // LOAD_BLOCK
    for attempt in range(1, retries + 1):
        t0 = time.time()
        ser.reset_input_buffer()
        ser.write(encode_begin(n))
        ser.write(encode_params(P, tag))
        chunk = bytearray()
        for b in range(nblk):
            chunk += encode_data(b * LOAD_BLOCK, x[b * LOAD_BLOCK:(b + 1) * LOAD_BLOCK])
            if len(chunk) >= 6900 or b == nblk - 1:       # ~75 ms of link time per write
                ser.write(bytes(chunk))
                chunk = bytearray()
                if progress:
                    progress((b + 1) / nblk)
        ser.write(encode_end())
        rep = _wait_report(ser, 3.0, want_end=True)
        ok = (rep is not None and rep["tag"] == tag and rep["length"] == n and rep["good"] == nblk
              and rep["bad"] == 0 and rep["dsum"] == want_sum)
        if ok:
            log(f"uploaded {name}: {n} samples in {time.time() - t0:.1f} s, "
                f"{nblk}/{nblk} blocks, sum check OK")
            return rep
        log(f"upload attempt {attempt} failed: {rep}")
    raise RuntimeError(f"upload of {name} failed after {retries} attempts")
