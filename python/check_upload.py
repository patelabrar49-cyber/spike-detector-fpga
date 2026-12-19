"""
check_upload.py - build the upload test stimulus, and check the result.

    python check_upload.py make  C_Easy2_noise01   -> sim/run/upload_bytes.mem + tb_upload_params.svh
    python check_upload.py check C_Easy2_noise01   -> checks sim/run/uart_bytes_upload.txt

The stimulus is exactly what datasets.upload() sends, plus a QUERY first and
one DATA block with a broken checksum (which the FPGA must reject and count).
"""
import os
import sys

import numpy as np

import datasets as D
from spike_model import (LOAD_BLOCK, ROOT, StreamParser, dataset_tag, encode_begin, encode_data,
                         encode_end, encode_params, encode_query, samples_sum)

RUN = os.path.join(ROOT, "sim", "run")
AFTER = 40000                                   # samples run on the new recording


def make(name):
    x, P, tag = D.load_set(name)
    n = len(x)
    s = bytearray(encode_query()) + encode_begin(n) + encode_params(P, tag)
    bad = bytearray(encode_data(0, x[:LOAD_BLOCK]))
    bad[-1] ^= 0x5A                             # corrupt the checksum
    s += bad
    for b in range((n + LOAD_BLOCK - 1) // LOAD_BLOCK):
        s += encode_data(b * LOAD_BLOCK, x[b * LOAD_BLOCK:(b + 1) * LOAD_BLOCK])
    s += encode_end()
    os.makedirs(RUN, exist_ok=True)
    with open(os.path.join(RUN, "upload_bytes.mem"), "w") as f:
        f.write("\n".join(f"{v:02x}" for v in s) + "\n")
    with open(os.path.join(RUN, "tb_upload_params.svh"), "w") as f:
        f.write(f"localparam int UP_BYTES = {len(s)};\nlocalparam int UP_AFTER = {AFTER};\n")
    print(f"stimulus: {len(s)} bytes ({len(s) * 10 / 921600:.1f} s at 921,600 baud)")


def check(name):
    x, P, tag = D.load_set(name)
    n = len(x)
    nblk = (n + LOAD_BLOCK - 1) // LOAD_BLOCK
    data = bytes(int(l, 16) for l in open(os.path.join(RUN, "uart_bytes_upload.txt")) if l.strip())
    p = StreamParser()
    msgs = p.feed(data)
    reps = [m for m in msgs if m["type"] == "report"]
    ok = p.n_bad == 0
    print(f"bytes {p.bytes_in}, messages {p.n_ok}, checksum errors {p.n_bad}")
    builtin = dataset_tag(D.json.load(open(os.path.join(D.DATA_DIR, "params.json")))["SOURCE"])
    if len(reps) != 2:
        print(f"FAIL: expected 2 reports (QUERY, END), got {len(reps)}")
        sys.exit(1)
    q, e = reps
    print(f"QUERY  tag {q['tag']:08x} (built-in {builtin:08x}), length {q['length']}, loading {q['loading']}")
    ok &= q["tag"] == builtin and not q["loading"] and not q["after_end"]
    print(f"END    tag {e['tag']:08x} (want {tag:08x}), length {e['length']} (want {n}), "
          f"good {e['good']} (want {nblk}), bad {e['bad']} (want 1), "
          f"sum {e['dsum']:08x} (want {samples_sum(x):08x})")
    ok &= (e["tag"] == tag and e["length"] == n and e["good"] == nblk and e["bad"] == 1
           and e["dsum"] == samples_sum(x) and e["after_end"])
    # spike packets after the upload must be the NEW recording's, from sample 0
    after = msgs[msgs.index(e) + 1:]
    exp = {}
    for line in open(os.path.join(D.set_dir(name), "expected_events.csv")).readlines()[1:]:
        f = line.strip().split(",")
        exp[int(f[0])] = int(f[5], 16)
    ev = [m for m in after if m["type"] == "event"]
    st = [m for m in after if m["type"] == "status"]
    match = sum(1 for m in ev if exp.get(m["ts"]) == m["packet"])
    last = max((m["idx"] for m in st), default=0)          # last sample index the board reported
    want = [t for t in exp if t + 40 < last]
    print(f"AFTER  {match} of {len(ev)} spike packets bit-exact with the Python model of {name}; "
          f"{len(want)} expected; first status idx {st[0]['idx'] if st else None} (restarted from 0)")
    missing = [t for t in want if t not in {m["ts"] for m in ev}]
    print(f"       expected spikes up to sample {last}: {len(want)}, missing {len(missing)}")
    ok &= len(ev) > 0 and match == len(ev) and not missing and st and st[0]["idx"] < 1000
    print("RESULT:", "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    {"make": make, "check": check}[sys.argv[1]](sys.argv[2])
