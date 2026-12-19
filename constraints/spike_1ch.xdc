## =============================================================================
## spike_1ch.xdc - ZCU102 constraints for the single-channel spike detector
## Clock, reset, LED and DIP pins: same as your verified demos (UG1182 v1.5).
## UART: UG1182 Table 3-16, CP2108 channel 2 (PL side, HD bank 49).
## =============================================================================

## 125 MHz differential system clock (CLK_125)
set_property PACKAGE_PIN G21      [get_ports clk_p]
set_property PACKAGE_PIN F21      [get_ports clk_n]
set_property IOSTANDARD  LVDS_25  [get_ports {clk_p clk_n}]
create_clock -period 8.000 -name sys_clk [get_ports clk_p]

## CPU_RESET pushbutton SW20 (active-high) - restarts the replay
set_property PACKAGE_PIN AM13     [get_ports rst]
set_property IOSTANDARD  LVCMOS33 [get_ports rst]

## PL-side USB-UART: FPGA transmits on F13 (net UART2_RXD_I_FPGA_TXD)
## Check this line against the official ZCU102 master XDC for your board revision.
set_property PACKAGE_PIN F13      [get_ports uart_txd]
set_property IOSTANDARD  LVCMOS33 [get_ports uart_txd]
## Laptop -> FPGA on E13 (net UART2_TXD_O_FPGA_RXD): recording uploads
set_property PACKAGE_PIN E13      [get_ports uart_rxd]
set_property IOSTANDARD  LVCMOS33 [get_ports uart_rxd]

## User LEDs (active-high)
set_property PACKAGE_PIN AG14 [get_ports {led[0]}]  ;# DS38  heartbeat
set_property PACKAGE_PIN AF13 [get_ports {led[1]}]  ;# DS37  armed
set_property PACKAGE_PIN AE13 [get_ports {led[2]}]  ;# DS39  raw mode
set_property PACKAGE_PIN AJ14 [get_ports {led[3]}]  ;# DS40  overflow
set_property PACKAGE_PIN AJ15 [get_ports {led[4]}]  ;# DS41  neuron A
set_property PACKAGE_PIN AH13 [get_ports {led[5]}]  ;# DS42  neuron B
set_property PACKAGE_PIN AH14 [get_ports {led[6]}]  ;# DS43  neuron C
set_property PACKAGE_PIN AL12 [get_ports {led[7]}]  ;# DS44  any spike
set_property IOSTANDARD LVCMOS33 [get_ports {led[*]}]

## 8-position DIP switch SW13 (active-high)
set_property PACKAGE_PIN AN14 [get_ports {dip_sw[0]}]
set_property PACKAGE_PIN AP14 [get_ports {dip_sw[1]}]
set_property PACKAGE_PIN AM14 [get_ports {dip_sw[2]}]
set_property PACKAGE_PIN AN13 [get_ports {dip_sw[3]}]
set_property PACKAGE_PIN AN12 [get_ports {dip_sw[4]}]
set_property PACKAGE_PIN AP12 [get_ports {dip_sw[5]}]
set_property PACKAGE_PIN AL13 [get_ports {dip_sw[6]}]
set_property PACKAGE_PIN AK13 [get_ports {dip_sw[7]}]
set_property IOSTANDARD LVCMOS33 [get_ports {dip_sw[*]}]

## Human-speed / asynchronous I/O: no timing paths
set_false_path -from [get_ports {rst dip_sw[*] uart_rxd}]
set_false_path -to   [get_ports {led[*] uart_txd}]
