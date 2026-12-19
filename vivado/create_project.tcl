# =============================================================================
# create_project.tcl - creates the Vivado project for the spike detector.
#
# In Vivado: Tcl Console (bottom of the window), type:
#     cd C:/Users/patel/FPGA_Projects/spike_1ch/vivado
#     source create_project.tcl
# (forward slashes, even on Windows)
#
# Re-run it after python/train.py has regenerated params.svh / samples.mem
# (it rebuilds the project from scratch, which is quick).
# =============================================================================
set here [file normalize [file dirname [info script]]]
set root [file normalize $here/..]

create_project spike_1ch $root/build -part xczu9eg-ffvb1156-2-e -force

# ---- design sources
add_files -norecurse [list \
    $root/rtl/neo_detector.sv \
    $root/rtl/spike_core.sv \
    $root/rtl/sample_ram.sv \
    $root/rtl/uart_rx.sv \
    $root/rtl/loader.sv \
    $root/rtl/uart_tx.sv \
    $root/rtl/tx_framer.sv \
    $root/rtl/spike_1ch_system.sv \
    $root/rtl/spike_1ch_top.sv ]
add_files -norecurse $root/rtl/generated/params.svh
set_property file_type {Verilog Header} [get_files params.svh]
add_files -norecurse $root/rtl/generated/samples.mem
set_property include_dirs [list $root/rtl/generated] [get_filesets sources_1]
set_property top spike_1ch_top [get_filesets sources_1]

# ---- constraints
add_files -fileset constrs_1 -norecurse $root/constraints/spike_1ch.xdc

# ---- simulation (tb_spike_core = RTL vs Python, every spike packet)
add_files -fileset sim_1 -norecurse [list \
    $root/sim/tb_spike_core.sv \
    $root/sim/tb_system.sv \
    $root/sim/generated/tb_params.svh \
    $root/sim/generated/expected_events.mem ]
set_property file_type {Verilog Header} [get_files tb_params.svh]
set_property include_dirs [list $root/rtl/generated $root/sim/generated] [get_filesets sim_1]
set_property top tb_spike_core [get_filesets sim_1]
set_property top_lib xil_defaultlib [get_filesets sim_1]

update_compile_order -fileset sources_1
update_compile_order -fileset sim_1

puts ""
puts "=================================================================="
puts " Project created in $root/build"
puts " Next:  simulate  -> Flow Navigator: Run Simulation > Run Behavioral"
puts "                     Simulation, then click 'Run All' and look for PASS"
puts "        build     -> source build.tcl"
puts "=================================================================="
