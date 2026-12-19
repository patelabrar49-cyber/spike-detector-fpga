# =============================================================================
# build.tcl - synthesis, implementation, bitstream, and reports.
#
# Vivado Tcl Console:
#     cd C:/Users/patel/FPGA_Projects/spike_1ch/vivado
#     source build.tcl
#
# Output: spike_1ch/spike_1ch_top.bit   and   spike_1ch/results/*.txt
# (Synthesis reads the 480,000-sample recording into block RAM, so the
#  first build can take 10-20 minutes.)
# =============================================================================
set here [file normalize [file dirname [info script]]]
set root [file normalize $here/..]

if {[catch {current_project}]} {
    open_project $root/build/spike_1ch.xpr
}
reset_run synth_1
launch_runs synth_1 -jobs 4
wait_on_run synth_1
if {[get_property PROGRESS [get_runs synth_1]] != "100%"} { error "synthesis failed - see the Messages tab" }

launch_runs impl_1 -to_step write_bitstream -jobs 4
wait_on_run impl_1
if {[get_property PROGRESS [get_runs impl_1]] != "100%"} { error "implementation failed - see the Messages tab" }

open_run impl_1
file mkdir $root/results
report_utilization    -file $root/results/utilization.txt
report_timing_summary -file $root/results/timing.txt
report_power          -file $root/results/power.txt

set bit [glob $root/build/spike_1ch.runs/impl_1/*.bit]
file copy -force $bit $root/spike_1ch_top.bit

set wns [get_property SLACK [get_timing_paths -max_paths 1 -nworst 1 -setup]]
puts ""
puts "=================================================================="
puts " Bitstream:  $root/spike_1ch_top.bit"
puts " Worst setup slack: $wns ns   (must be >= 0)"
puts " Reports:    $root/results/utilization.txt, timing.txt, power.txt"
puts " Next:       source program_board.tcl"
puts "=================================================================="
