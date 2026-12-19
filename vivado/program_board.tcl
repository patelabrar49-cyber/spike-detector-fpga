# =============================================================================
# program_board.tcl - send spike_1ch_top.bit to the ZCU102 over JTAG.
#
# Board: 12 V power on, SW6 in JTAG boot mode (as for your LED demos),
#        JTAG micro-USB cable connected.
# Vivado Tcl Console:
#     cd C:/Users/patel/FPGA_Projects/spike_1ch/vivado
#     source program_board.tcl
# The design is lost when the board is powered off: run this again each time.
# =============================================================================
set here [file normalize [file dirname [info script]]]
set root [file normalize $here/..]

open_hw_manager
connect_hw_server -allow_non_jtag
open_hw_target
set dev [lindex [get_hw_devices xczu9*] 0]
current_hw_device $dev
refresh_hw_device -update_hw_probes false $dev
set_property PROGRAM.FILE $root/spike_1ch_top.bit $dev
program_hw_devices $dev
close_hw_target
disconnect_hw_server
puts ""
puts "=================================================================="
puts " Programmed. LED DS38 should blink once per second, DS37 turns on"
puts " after ~0.7 s (detector armed), and DS44 flashes on spikes."
puts " Now run on the laptop:   python dashboard.py"
puts "=================================================================="
