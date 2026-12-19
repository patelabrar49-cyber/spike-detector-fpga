# Single-channel spike detector on the ZCU102

A recording from the Wave_Clus dataset is stored in the FPGA's block RAM and
replayed at 24 kHz. The FPGA:

- detects spikes (NEO energy and an adaptive threshold)
- measures three features of each spike
- decides which neuron fired (nearest cluster centre)
- sends one 64-bit packet per spike to the laptop over USB

The laptop dashboard shows:

- the signal, with each detection marked
- a raster plot of the spikes
- the feature space
- the spike waveforms for each neuron
- live statistics, including a live check that each packet from the board is bit-for-bit what the Python model predicts

```
spike_1ch/
├── data/              Wave_Clus .mat file goes here; generated params.json, dataset.npz ...
├── python/            golden model, training, dashboard, checking and evaluation scripts
├── rtl/               SystemVerilog (the design)
│   └── generated/     params.svh + samples.mem   <- written by train.py / make_dataset.py
├── sim/               testbenches (+ generated/ expected outputs)
├── constraints/       spike_1ch.xdc (pins)
├── vivado/            create_project.tcl, build.tcl, program_board.tcl
├── results/           reports and figures
└── logs/              everything the dashboard receives from the board (.bin)
```

> **Data not included.** The Wave_Clus recordings, and the files generated from them
> (`rtl/generated/samples.mem`, `sim/generated/expected_events.mem`, `data/*.npz`,
> `data/expected_events.csv`), are not part of this repository. Download the simulated
> dataset (Quian Quiroga et al., *Neural Computation*, 2004) from the
> [University of Leicester](https://figshare.le.ac.uk/articles/dataset/Simulated_dataset/11897595),
> put the `.mat` files in `spike_1ch/Simulator/`, and run step 1. The trained settings for
> C_Easy1_noise005 (`rtl/generated/params.svh`, `data/params.json`) are included.

### Results (C_Easy1_noise005, test half 30–50 s, never used for training)

| | Python model | RTL simulation |
|---|---|---|
| RTL vs Python | – | **1124 / 1124 packets bit-exact** |
| Spikes detected (sensitivity) | 97.1 % | 97.0 % |
| Detections that are real (precision) | 99.4 % | 99.3 % |
| False detections | 0.36 / s | 0.40 / s |
| Correct neuron | 97.4 % | 97.5 % |
| Correct neuron, non-overlapping spikes | 99.9 % | 99.9 % |
| Overlapping spikes found | 88.3 % | 88.0 % |
| Data rate | 384 kb/s raw → 3.57 kb/s events (99.07 % less) | |

**Implementation on the ZCU102 (XCZU9EG), from `results/`:**

| | |
|---|---|
| Clock | 125 MHz, timing met (worst setup slack 2.938 ns, worst hold slack 0.007 ns) |
| LUTs | 3,127 (1.14 %) |
| Flip-flops | 3,785 (0.69 %) |
| DSP slices | 7 (0.28 %) |
| Block RAM | 222 RAMB36 (24.3 %), almost all of it holding the 20 s recording |

The design runs on the board, and the dashboard checks every packet the board sends
against the Python model as it arrives.

---

## 0. One-time setup (laptop)

1. **Python packages.** Open a Command Prompt in `spike_1ch\python` and run:
   ```
   py -m pip install -r requirements.txt
   ```
2. **USB-UART driver.** Install the Silicon Labs **CP210x VCP driver** (version 6.7.0 or later).
   With the board on and the second cable plugged into **J83**, Device Manager
   → *Ports (COM & LPT)* shows four ports. The FPGA's one is
   **"Silicon Labs Quad CP2108 USB to UART Bridge: Interface 2 (COMx)"**.

## 1. Prepare the data

Put the Wave_Clus `.mat` files in `spike_1ch\Simulator\` (see *Data not included* above). Then:

```
cd spike_1ch\python
py make_dataset.py ..\Simulator\C_Easy1_noise005.mat
py train.py
```

- `make_dataset.py` splits the 60 s recording into two halves:
  - **train**: 0–30 s
  - **test**: 30–50 s, which goes into the FPGA (`rtl/generated/samples.mem`)
- `train.py` uses only the training half. It:
  - measures the lag between Wave_Clus spike times and NEO triggers
  - sweeps the threshold multiplier C
  - picks the feature weights
  - runs k-means to find the cluster centres, after dropping the 2 % most extreme feature values (overlapping spikes). No neuron labels are used for this.
  - writes `rtl/generated/params.svh`
  - predicts exactly what the board must send on the test half (`sim/generated/expected_events.mem`, `data/expected_events.csv`)

  It prints the detection and classification scores of the model.

You can try the dashboard straight away without the board:
```
py dashboard.py --demo
```

## 2. Simulate (RTL must equal Python before you touch the board)

Vivado → **Tcl Console**:
```
cd <your path>/spike_1ch/vivado
source create_project.tcl
```
Then **Flow Navigator → Run Simulation → Run Behavioral Simulation**, and click
**Run All** (▶|). It takes a few minutes. The Tcl console must end with:
```
PASS: NNNN of NNNN spike packets bit-exact with the Python model
```
`tb_spike_core` feeds 500,000 samples (one full pass plus the loop wrap) and
compares every 64-bit packet with Python.

## 3. Build the bitstream

```
source build.tcl
```
It takes 10–20 minutes the first time, because the recording goes into block RAM. Check:
- the printed worst setup slack is ≥ 0
- `results/utilization.txt` and `results/timing.txt` give the resource and timing numbers

## 4. Connect and program the board

| Cable | Board connector | Purpose |
|---|---|---|
| 12 V supply | power jack, then switch on | power |
| micro-USB (your USB-A cable) | JTAG port (same as the LED demos) | programming |
| micro-USB (USB-C cable) | **J83** USB-UART | spike data to the laptop |

Keep **SW6 in JTAG boot mode**, as for the LED demos. Then:
```
source program_board.tcl
```
The design is lost at power-off, so program the board again after each power cycle.

## 5. Run the dashboard

```
cd spike_1ch\python
py dashboard.py              (finds "Interface 2" automatically)
py dashboard.py --port COM7  (if it can't)
```

**DIP switch SW13**

| Switch | Meaning |
|---|---|
| [3:0] | Threshold C. All OFF = the value `train.py` chose. The other 15 settings are listed at the bottom of `params.svh`. The bit-exact check only applies at 0000. |
| [7] | ON = also stream the raw samples. The trace then comes from the board instead of from the file on the laptop. |
| [6:4] | unused |

**LEDs**

| LED | Meaning |
|---|---|
| DS38 | heartbeat (1 Hz) |
| DS37 | detector armed (after 0.7 s warm-up) |
| DS39 | raw mode |
| DS40 | overflow (should stay off) |
| DS41 / DS42 / DS43 | neuron A / B / C spike |
| DS44 | any spike |

**CPU_RESET (SW20)** restarts the replay from the beginning. The dashboard notices the restart and clears its counters.


## Switching recordings without rebuilding (added 10 Dec 2026)

The bitstream can now receive a recording from the laptop, so **one build covers every
Wave_Clus file**. The recording built into the bitstream (C_Easy1_noise005) is still what
the board starts with after programming or power-on.

- **In the dashboard:** pick a recording from the *Recording* menu, then **Load onto board**.
  The upload takes about 11 s. The board then restarts the replay with the new recording and
  its own trained settings, and the bit-exact check and scores switch to that recording.
- **From the command line:**
  ```
  py switch_dataset.py --list              (what is prepared, and what the board holds)
  py switch_dataset.py C_Easy2_noise01     (upload it)
  ```
- **New recordings:** put the .mat in `Simulator\` and run `py switch_dataset.py --prepare-all`
  (about 40 s per file; it never touches the files built into the bitstream).

How it works:
- The FPGA's UART receiver uses pin E13 (laptop to FPGA, same J83 cable).
- `loader.sv` writes the recording into the block RAM and loads the trained settings into
  registers. Those settings are the threshold table, cluster centres, weights and scaling,
  which used to be fixed constants.
- Every message has a checksum. After the upload the FPGA adds up the whole memory and reports
  the total; `datasets.py` compares it with its own and re-sends if they differ.
- Protocol details are in `rtl/loader.sv`.
- Tested in `sim/tb_upload.sv`: an upload of C_Easy2_noise01 into the running design, including
  one deliberately corrupted block. All 15,000 blocks were accepted, the bad one was rejected,
  the memory sum matched, and every spike afterwards was bit-exact with Python.

## 6. How we know it is doing the right thing

There are five independent checks:

1. **Golden model.** `python/spike_model.py` defines every operation in integer
   arithmetic. It is the specification.
2. **RTL = Python, every spike.** `tb_spike_core` (step 2) compares each 64-bit
   packet. (Also run with Verilator: every packet identical.)
3. **Full design incl. UART.** `tb_system` runs ROM → detector → framer → UART
   with a receiver model. `check_uart.py` then decodes the bytes with the
   dashboard's own parser, and checks:
   - checksums
   - every raw sample against the file
   - status timing
   - every event

   (Result: 0 errors.)
4. **Real board = Python, live.** The dashboard's last tile counts board packets
   that are identical to the Python prediction for the same sample, e.g.
   `1064/1064`. Afterwards you can check the whole log too:
   ```
   py check_uart.py ..\logs\capture_YYYYMMDD_HHMMSS.bin
   ```
   Turn on raw mode (SW13[7]) as well, and this also proves every sample in block
   RAM reached the detector unchanged.
5. **Against biology (ground truth).** Wave_Clus says exactly when each neuron
   fired. The dashboard and `evaluate.py` report:
   - sensitivity
   - false detections per second
   - classification accuracy, and the same for overlapping vs separate spikes

   The board is scored only on the test half, which training never saw.

## 7. Generating the results

```
py evaluate.py                                     (Python model)
py evaluate.py --capture ..\logs\capture_....bin   (the real board)
```
This writes `results/report.txt` and four figures:
- `threshold_sweep.png`
- `features.png`
- `confusion.png`
- `trace_example.png`

## Design numbers

| Item | Value |
|---|---|
| Sample rate | 125 MHz / 5208 = 24,001.5 Hz |
| Samples | 16-bit, Wave_Clus value × 8192 |
| NEO | ψ[n] = x[n]² − x[n−1]x[n+1], 33-bit |
| Threshold | (mean·C_q) >> CQ_FRAC, where mean = acc >> 12 (171 ms leaky average). ψ is clipped to [0, thr] and the mean is frozen during lockout. For Easy1: C = 47. |
| Warm-up | 16,384 samples (0.68 s) |
| Lockout | 24 samples (1 ms) |
| Feature window | 32 samples: 10 before the trigger, 22 from it (circular buffer of 64) |
| Features | Vpp (16 b); **signed** width = pos(min) − pos(max) (6 b, + = peak first, − = trough first); ψmax >> PSI_SHIFT (10 b) |
| Classifier | argmin_k Σ (f_i − μ_ki)² · 2^W_i, about 16 clocks. Weights = 1 / within-cluster variance, rounded to powers of two (Easy1: W = 0, 17, 8). |
| Packet | [63:59] ch, [58:35] timestamp, [34:19] Vpp, [18:13] width, [12:3] ψ, [2:0] cluster |
| UART | 921,600 baud 8N1. Messages A5 event (10 B), A6 raw (37 B), A7 status (11 B), each ending with an 8-bit sum. |
| Latency | spike at sample n → packet at sample n+22 (0.92 ms) plus about 60 clocks |

**Why width is signed.** In Easy1, neurons 1 and 2 have almost the same Vpp
and the same peak-to-trough distance (about 4 samples), but neuron 2's spike
is upside down: its trough comes first. With |width| the classifier got 64 %;
with the sign kept it gets 97 %. This directly answers *"what parameters
drive the classification"*: amplitude, shape polarity and duration.

**Limitations**
- k = 3 is taken from the ground truth.
- The 1 ms lockout loses most overlapping spikes.
- There is no band-pass filter, because the dataset doesn't need one.
- Cluster centres are fixed after training.

## Troubleshooting

| Problem | What to check |
|---|---|
| Dashboard says *waiting for data* | - Wrong COM port: it must be **Interface 2**.<br>- Board not programmed.<br>- DS38 not blinking: the design isn't running. |
| Checksum errors keep rising | - Baud rate: must be 921600.<br>- Try a different USB cable or port. |
| Bit-exact tile says *paused* | DIP SW13[3:0] is not 0000. |
| `make_dataset.py` fails on a v7.3 .mat | `h5py` is needed. It's in `requirements.txt`. |
| Synthesis is very slow or runs out of memory | `py make_dataset.py ... --seconds 10`, then `py train.py`, then re-run `create_project.tcl`. |
