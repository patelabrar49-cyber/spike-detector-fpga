"""
check_uart.py - check a UART byte stream against the Python golden model.

Works on
  * the simulation output   sim/run/uart_bytes.txt  (one hex byte per line)
  * a capture from the real board, saved by dashboard.py (--log) or capture.py
    as a .bin file

    python check_uart.py ../sim/run/uart_bytes.txt --tick-div 400 --status-every 600
    python check_uart.py ../logs/board_capture.bin

Checks
  1. every message has a correct checksum (link integrity)
  2. RAW blocks: every sample equals the recording at that index (data path)
  3. STATUS: sample index advances by exactly STATUS_EVERY each time
  4. EVENTS: every spike packet equals the Python model's packet for that
     timestamp, and no expected spike is missing in the covered time range
"""
import argparse
import os
import sys

import numpy as np

from spike_model import DATA_DIR, POST, StreamParser, load_params, unpack_packet

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read_stream(path):
    if path.endswith(".txt"):
        with open(path) as f:
            return bytes(int(l, 16) for l in f if l.strip())
    with open(path, "rb") as f:
        return f.read()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("stream")
    ap.add_argument("--tick-div", type=int, default=5208)
    ap.add_argument("--status-every", type=int, default=6000)
    a = ap.parse_args()

    P = load_params()
    N = P["NUM_SAMPLES"]
    rom = np.array([int(l, 16) for l in open(os.path.join(REPO, "rtl", "generated", "samples.mem"))], np.int64)
    rom = np.where(rom >= 32768, rom - 65536, rom)
    exp = {}
    for line in open(os.path.join(DATA_DIR, "expected_events.csv")).readlines()[1:]:
        f = line.strip().split(",")
        exp[int(f[0]) & 0xFFFFFF] = int(f[5], 16)

    p = StreamParser()
    msgs = p.feed(read_stream(a.stream))
    kinds = {t: [m for m in msgs if m["type"] == t] for t in ("event", "raw", "status")}
    ok = True
    print(f"bytes {p.bytes_in}, messages {p.n_ok} "
          f"(events {len(kinds['event'])}, raw {len(kinds['raw'])}, status {len(kinds['status'])}), "
          f"checksum errors {p.n_bad}")
    ok &= p.n_bad == 0

    # ---- raw samples
    if kinds["raw"]:
        bad = 0
        gaps = 0
        prev = None
        for m in kinds["raw"]:
            for i, s in enumerate(m["samples"]):
                if s != rom[(m["idx0"] + i) % N]:
                    bad += 1
            if prev is not None and m["idx0"] != (prev + 16) & 0xFFFFFF:
                gaps += 1
            prev = m["idx0"]
        n = 16 * len(kinds["raw"])
        print(f"RAW    {n - bad} of {n} samples equal the recording; {gaps} gaps in the block sequence")
        ok &= bad == 0 and gaps == 0

    # ---- status
    if kinds["status"]:
        idx = [m["idx"] for m in kinds["status"]]
        steps = np.diff(idx) % (1 << 24)
        good = int(np.sum(steps == a.status_every))
        s = kinds["status"][-1]
        print(f"STATUS {good} of {len(steps)} steps = {a.status_every} samples; last: idx={s['idx']} "
              f"C={s['c_q'] / (1 << P.get('CQ_FRAC', 2)):g} thr={s['thr']} flags=0x{s['flags']:02x}")
        ok &= good == len(steps)
        if s["flags"] & 0x0C:
            print("       WARNING: overflow flag set (link could not keep up)")
            ok = False

    # ---- events
    ev = kinds["event"]
    if ev:
        match = sum(1 for m in ev if exp.get(m["ts"]) == m["packet"])
        unexpected = [m for m in ev if m["ts"] not in exp]
        wrong = [m for m in ev if m["ts"] in exp and exp[m["ts"]] != m["packet"]]
        lo = min(m["ts"] for m in ev)
        hi = max(m["ts"] for m in ev)
        missing = [t for t in exp if lo <= t <= hi and t not in {m["ts"] for m in ev}]
        print(f"EVENTS {match} of {len(ev)} spike packets bit-exact with the Python model; "
              f"{len(wrong)} different, {len(unexpected)} unexpected, {len(missing)} expected-but-missing "
              f"(time range {lo}..{hi})")
        for m in wrong[:5]:
            print(f"       ts={m['ts']}: board {m['packet']:016x}  python {exp[m['ts']]:016x}")
            print(f"         board  {unpack_packet(m['packet'])}")
            print(f"         python {unpack_packet(exp[m['ts']])}")
        ok &= match == len(ev) and not missing
    else:
        print("EVENTS none received")
        ok = False

    print("RESULT:", "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
