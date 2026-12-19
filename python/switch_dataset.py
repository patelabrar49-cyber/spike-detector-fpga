"""
switch_dataset.py - change the recording on the board without rebuilding it.

    py switch_dataset.py --prepare-all              # once: prepare every file in Simulator/
    py switch_dataset.py --list                     # what is prepared, what the board holds
    py switch_dataset.py C_Easy2_noise01            # upload it to the board (~11 s)
    py switch_dataset.py C_Easy2_noise01 --port COM10

The dashboard's dataset menu does the same thing. After an upload the board
restarts the replay from the start with the new recording and settings.
Power-cycling the board brings back the recording built into the bitstream.
"""
import argparse
import sys

import datasets as D


def open_port(port):
    import serial
    from dashboard import find_port
    return serial.Serial(port or find_port(), 921600, timeout=0.05)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("name", nargs="?", help="recording name, e.g. C_Easy2_noise01")
    ap.add_argument("--port")
    ap.add_argument("--prepare-all", action="store_true")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()

    if a.prepare_all:
        D.prepare_all()
    if a.list:
        print("prepared:", ", ".join(D.list_sets()) or "(none: run --prepare-all)")
        try:
            ser = open_port(a.port)
            rep = D.query(ser)
            if rep is None:
                print("board: no answer (old bitstream without uploads, or wrong port)")
            else:
                name = D.find_set_by_tag(rep["tag"]) or (
                    "built-in recording" if rep["tag"] == D.builtin_tag() else f"unknown tag {rep['tag']:08x}")
                print(f"board holds: {name} ({rep['length']} samples)")
        except Exception as e:                                   # noqa: BLE001
            print("board: not reachable:", e)
    if a.name:
        name = a.name.replace(".mat", "")
        if name not in D.list_sets():
            src = D.os.path.join(D.SIM_DIR, name + ".mat")
            if not D.os.path.exists(src):
                sys.exit(f"{name} is not prepared and {src} does not exist")
            D.prepare(src)
        ser = open_port(a.port)
        bar = lambda f: print(f"\r  uploading {100 * f:5.1f} %", end="", flush=True)
        D.upload(ser, name, progress=bar)
        print("\ndone: the board is now replaying", name)


if __name__ == "__main__":
    main()
