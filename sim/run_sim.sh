#!/usr/bin/env bash
# Run both testbenches with Verilator (Linux / WSL). On Windows use Vivado:
# see README.md, "Simulate in Vivado".
set -e
cd "$(dirname "$0")"
mkdir -p run && cd run
cp ../../rtl/generated/samples.mem ../generated/expected_events.mem .
INC="-I../../rtl -I../../rtl/generated -I../generated"
WARN="-Wall -Wno-fatal -Wno-DECLFILENAME -Wno-UNUSEDSIGNAL -Wno-WIDTHEXPAND -Wno-WIDTHTRUNC -Wno-BLKSEQ -Wno-UNUSEDPARAM"
RTL="../../rtl/neo_detector.sv ../../rtl/spike_core.sv"

echo "== tb_spike_core (RTL vs Python, every spike packet)"
verilator --binary --timing $WARN $INC --top-module tb_spike_core \
    $RTL ../tb_spike_core.sv --Mdir obj_core -o sim > build_core.log 2>&1 || { cat build_core.log; exit 1; }
./obj_core/sim

echo "== tb_system (ROM -> detector -> framer -> UART -> receiver model)"
verilator --binary --timing $WARN $INC --top-module tb_system \
    $RTL ../../rtl/sample_ram.sv ../../rtl/uart_rx.sv ../../rtl/loader.sv ../../rtl/tx_framer.sv ../../rtl/uart_tx.sv \
    ../../rtl/spike_1ch_system.sv ../tb_system.sv --Mdir obj_sys -o sim > build_sys.log 2>&1 || { cat build_sys.log; exit 1; }
./obj_sys/sim
python3 ../../python/check_uart.py uart_bytes.txt --tick-div 400 --status-every 600

echo "== tb_upload (laptop uploads a DIFFERENT recording through the UART receiver)"
python3 ../../python/check_upload.py make C_Easy2_noise01
verilator --binary --timing -O2 -Wno-fatal -Wno-lint -Wno-style $INC -I. --top-module tb_upload \
    $RTL ../../rtl/sample_ram.sv ../../rtl/uart_rx.sv ../../rtl/loader.sv ../../rtl/tx_framer.sv ../../rtl/uart_tx.sv \
    ../../rtl/spike_1ch_system.sv ../tb_upload.sv --Mdir obj_up -o sim > build_up.log 2>&1 || { cat build_up.log; exit 1; }
./obj_up/sim | grep -v "\.\.\. [0-9]"
python3 ../../python/check_upload.py check C_Easy2_noise01
