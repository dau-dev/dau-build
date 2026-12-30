"""Memory-mapped job shell project generation, for whatever board is composed.

Emits the Vivado project Tcl, pin constraints, and the lane-swizzle
implementation hook for a memory-mapped job shell. Every board fact --
part, host link (an XDMA personality, the JTAG masters of a board with no
PCIe endpoint, or the processor of a board that is its own host), pin
constraints, lane-to-GT-channel mapping, memory system -- arrives as the caller's ``PlatformDefinition``; this module holds none
and defaults to none. A board here would be one this library silently built
for.

The rules that ARE general, learned on hardware and paid for in bring-up:

- the PCIe personality must mirror a board's proven shell exactly. Where a
  bridge forwards only the 64-bit prefetchable window, 32-bit non-prefetch
  BARs still enumerate but every memory read returns all-ones -- a shell that
  looks alive and is memory-dead, so personalities are carried verbatim
  rather than reduced to the parameters that seem load-bearing;
- the lane-to-GT-channel mapping is applied as a pre-opt_design
  implementation hook and verified post-route, never as XDC: XDC-time LOCs
  conflict with the XDMA IP's internal BEL/LOC constraints;
- BRAM staging addresses follow DEFAULT_STREAM_JOB_REGISTER_CONTRACT.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from ccflow import BaseModel
from pydantic import ConfigDict, model_validator

from dau_build.platforms import JtagAxiMasters, PlatformDefinition, ProcessorSystem, WidthTier


class MmJobShellRequest(BaseModel):
    """Inputs for generating the MM job shell project. The caller supplies
    the generated binding sources as (filename, text) pairs — dau-build is
    generic platform integration and generates the *project*, never the
    domain HDL. The target board is the composed ``platform``
    (``PlatformDefinition``, required): part, XDMA personality, pin
    constraints, and lane swizzle all come from it (``part`` is an explicit
    override; ``resolved_part`` is what the project builds with). Staging
    addresses are plain values; DAU flows pass their register-contract
    numbers."""

    model_config = ConfigDict(frozen=True)

    output_root: Path
    hdl_sources: tuple[Path, ...]
    generated_sources: tuple[tuple[str, str], ...]
    top_module: str
    # REQUIRED, not defaulted. dau-build carries no board at all: a request
    # that silently adopted one board would synthesize, constrain and price
    # another board's design for the wrong part, and nothing downstream would
    # say so. The caller names its board, and a caller may name it in its own
    # defaults -- a module that IS one board's may honestly assume it, which
    # a general-purpose library never can.
    platform: PlatformDefinition
    part: str | None = None
    input_buffer_address: int = 0x0000_0000
    output_buffer_address: int = 0x0010_0000
    register_window_offset: int = 0x0000_1000
    input_bram_bytes: int = 0x0002_0000  # 128 KiB
    output_bram_bytes: int = 0x0000_1000  # 4 KiB
    jobs: int = 12
    # run Vivado's post-route physical optimization: it can close a path a
    # few tens of picoseconds short (the IP's own, crowded by a large design)
    # at the cost of a longer implementation
    post_route_phys_opt: bool = False
    # a Vivado implementation strategy for impl_1 (Performance_Explore,
    # Performance_ExplorePostRoutePhysOpt, ...); None keeps Vivado's default
    impl_strategy: str | None = None

    @model_validator(mode="after")
    def _bridge_writes_the_staging(self) -> MmJobShellRequest:
        if self.platform.host_link.processor is not None:
            raise ValueError(
                f"platform {self.platform.name!r}: the block RAM shell is staged by the bridge's memory master, and a processor "
                "bridge has none; its memory is the processor's DDR, so use the DDR shell"
            )
        return self

    @property
    def resolved_part(self) -> str:
        """The FPGA part the project builds with: the explicit ``part``
        override when given, else the platform's part."""
        return self.part or self.platform.part


class MmDdrJobShellRequest(BaseModel):
    """Inputs for generating the DDR-staged MM job shell project: the MM
    job shell with the block RAM staging replaced by the memory controller
    shared between the XDMA memory path and the job top's AXI4 master. The
    target board is the composed ``platform`` (required); its memory tier
    states the addressed DDR size and its controller. A 7-series tier carries
    its MIG project (``mig_prj_xml``), written into the project beside the
    build script; there the XADC feeds the controller's temperature
    compensation and is host-readable in the upper half of the AXI-Lite BAR.
    An UltraScale tier carries its ``ddr4`` controller configuration. A
    ``processor_port`` tier is the DDR of the processor that is the host
    link's bridge: the host holds it as its own memory, so only the job's
    masters reach it from the fabric. The register aperture is the same
    every way."""

    model_config = ConfigDict(frozen=True)

    output_root: Path
    hdl_sources: tuple[Path, ...]
    generated_sources: tuple[tuple[str, str], ...]
    top_module: str
    platform: PlatformDefinition
    part: str | None = None
    register_window_offset: int = 0x0000_1000
    xadc_window_offset: int = 0x0001_0000
    # the job top's memory-read width (the width-tier knob): 64 = the classic
    # single shared M_AXI job master; wider tiers mean the top exposes a wide
    # read-only M_AXI_R plus the narrow write M_AXI_W, wired as two
    # smartconnect slaves. Mirrors the composition's data_width.
    data_width: WidthTier = 64
    jobs: int = 12
    # see MmJobShellRequest.post_route_phys_opt and impl_strategy
    post_route_phys_opt: bool = False
    impl_strategy: str | None = None

    @model_validator(mode="after")
    def _width_within_platform_tiers(self) -> MmDdrJobShellRequest:
        # the catalog gate at the source: a width outside the platform's
        # tier list never reaches tcl generation
        return self.check_width_tier()

    @model_validator(mode="after")
    def _memory_carries_its_controller(self) -> MmDdrJobShellRequest:
        memory = self.platform.memory
        if memory.technology != "bram" and memory.ddr4 is None and not memory.mig_prj_xml and memory.processor_port is None:
            raise ValueError(
                f"platform {self.platform.name!r} memory tier {memory.name!r} carries no mig_prj_xml and no ddr4 controller; the DDR shell needs one"
            )
        if (memory.processor_port is None) != (self.platform.host_link.processor is None):
            raise ValueError(
                f"platform {self.platform.name!r} memory tier {memory.name!r}: a processor bridge has no memory master in the fabric, "
                "so its host reaches only the processor's DDR, and that DDR is reached only through the processor; "
                "the host link's processor and the tier's processor_port come together"
            )
        if memory.mig_prj_xml and re.search(r"<XADC_En>\s*Enabled\s*</XADC_En>", memory.mig_prj_xml):
            raise ValueError(
                f"platform {self.platform.name!r} memory tier {memory.name!r}: its MIG project enables the controller's own XADC; "
                "the shell instantiates the XADC and feeds the controller's temperature input, so the project must set XADC_En to Disabled"
            )
        return self

    def check_width_tier(self) -> MmDdrJobShellRequest:
        """Refuse a data width outside the platform's tiers. The validator
        runs it at construction; tcl generation runs it again because
        ``model_copy`` skips validators."""
        if self.data_width not in self.platform.width_tiers:
            raise ValueError(
                f"data_width {self.data_width} is not a width tier of platform {self.platform.name!r} (width_tiers={list(self.platform.width_tiers)})"
            )
        return self

    @property
    def resolved_part(self) -> str:
        """The FPGA part the project builds with: the explicit ``part``
        override when given, else the platform's part."""
        return self.part or self.platform.part

    @property
    def staged_mig_prj_name(self) -> str:
        """The name the MIG project is written under inside the project."""
        return f"{self.platform.name}_mig.prj"

    @property
    def ddr_bytes(self) -> int:
        """The addressed DDR size: the platform memory tier's capacity."""
        return self.platform.memory.capacity_bytes


def _gt_channel_ref_name(lane_placements: tuple[tuple[int, str], ...]) -> str:
    """The GT channel cell REF_NAME the swizzle targets, derived from the
    placement site names (``GTPE2_CHANNEL_X0Y7`` -> ``GTPE2_CHANNEL`` on an
    Artix GTP part, ``GTXE2_CHANNEL_X0Y7`` -> ``GTXE2_CHANNEL`` on Kintex-7
    GTX boards) — one source, so the hook follows the platform's transceiver
    family without a code path per board."""
    return lane_placements[0][1].rsplit("_X", 1)[0]


def gt_lane_swizzle_hook_tcl(lane_placements: tuple[tuple[int, str], ...]) -> str:
    """Pre-opt_design hook applying the platform's lane swizzle, version-robust
    across XDMA internal hierarchy renames. The GT channel family (GTP/GTX) is
    derived from the placement site names.

    The mapping is the caller's. It used to default to one board's, which made
    every board that forgot to pass its own silently inherit a lane order that
    is wrong everywhere else — and a mis-swizzled link trains at a reduced
    width rather than failing, so nothing downstream would have said so."""
    swizzle_pairs = " ".join(f"{lane} {channel}" for lane, channel in lane_placements)
    lane_count = len(lane_placements)
    channel_ref = _gt_channel_ref_name(lane_placements)
    return f"""# GENERATED by dau_build.mm_shell — do not edit.
# Pre-opt_design implementation hook: apply the board's PCIe lane swizzle
# after the IP's own XDC constraints, per CRITICAL WARNING 18-4427 guidance.
set swizzle {{{swizzle_pairs}}}
set lane_cells [dict create]
set gts [get_cells -hierarchical -quiet -filter {{REF_NAME == {channel_ref} || ORIG_REF_NAME == {channel_ref}}}]
foreach cell $gts {{
    if {{[regexp {{pipe_lane\\[(\\d+)\\]}} $cell -> lane]}} {{
        dict set lane_cells $lane $cell
    }}
}}
if {{[dict size $lane_cells] != {lane_count}}} {{
    error "gt_lane_swizzle: expected {lane_count} {channel_ref} lane cells, found [dict size $lane_cells]"
}}
# two-phase: release every lane's LOC first, then place — interleaved
# reset/set hits "bel is occupied" when a target site is still held by a
# not-yet-processed lane (Vivado 12-2285, a CRITICAL WARNING that silently
# leaves lanes crossed)
foreach {{lane channel}} $swizzle {{
    reset_property -quiet LOC [dict get $lane_cells $lane]
}}
foreach {{lane channel}} $swizzle {{
    set cell [dict get $lane_cells $lane]
    set_property LOC $channel $cell
    set got [get_property LOC $cell]
    if {{$got ne $channel}} {{
        error "gt_lane_swizzle: pipe_lane\\[$lane\\] LOC is '$got', wanted $channel"
    }}
    puts "gt_lane_swizzle: pipe_lane\\[$lane\\] ($cell) -> $channel"
}}
"""


_CONSTRAINTS_BANNER = "# GENERATED by dau_build.mm_shell — do not edit.\n"


def shell_constraints_xdc(platform: PlatformDefinition) -> str:
    """Pin constraints for the MM job shell of a registered platform (no GT
    LOCs — a lane swizzle, when the board has one, is applied by the
    implementation hook). The text is the platform's ``constraints_xdc``
    config data behind the generator banner."""
    return _CONSTRAINTS_BANNER + platform.constraints_xdc


def ddr_shell_constraints_xdc(platform: PlatformDefinition) -> str:
    """MM shell pin constraints extended with the platform memory system's
    additions (``memory.constraints_xdc``)."""
    base = shell_constraints_xdc(platform)
    if not platform.memory.constraints_xdc:
        return base
    return base + "\n" + platform.memory.constraints_xdc


def _constrains_port(platform: PlatformDefinition, port: str) -> bool:
    """Whether the platform's constraints place the top-level ``port``."""
    return _places_port(platform.constraints_xdc, port)


def _places_port(constraints: str, port: str) -> bool:
    return re.search(rf"get_ports\s+\{{?{re.escape(port)}\b", constraints) is not None


@dataclass(frozen=True)
class _HostBridge:
    """What a shell wires to, whatever connects the host: the block design
    Tcl that creates the bridge, its memory-path and register masters with
    their address spaces, and the clock and reset the shell runs from (Tcl
    object expressions, since a clock may be a pin or a port). A bridge whose
    host holds the memory itself has no memory master and no memory space,
    and no BRAM shell banner, since that shell refuses it.
    ``register_base`` is where the register space puts the aperture's
    window."""

    name: str
    clock_name: str
    bram_banner: str
    ddr_banner: str
    cells: str
    memory_master: str | None
    register_master: str
    memory_space: str | None
    register_space: str
    clock: str
    reset: str
    register_base: int = 0


def _host_bridge(platform: PlatformDefinition) -> _HostBridge:
    """The bridge the platform's host link selects."""
    if platform.host_link.jtag_axi is not None:
        return _jtag_axi_bridge(platform.host_link.jtag_axi)
    if platform.host_link.processor is not None:
        return _processor_bridge(platform.host_link.processor)
    return _xdma_bridge(platform)


def _xdma_bridge(platform: PlatformDefinition) -> _HostBridge:
    """The PCIe front end, carrying the platform's COMPLETE XDMA
    personality: a board's proven parameter set goes in verbatim, never
    reduced to the subset that looks load-bearing."""
    xdma_config = platform.host_link.xdma_personality.to_tcl_config()
    if platform.host_link.split_reference_clock:
        reference_clock = (
            "connect_bd_net [get_bd_pins refclk_buf/IBUF_OUT] [get_bd_pins xdma_0/sys_clk_gt]\n"
            "connect_bd_net [get_bd_pins refclk_buf/IBUF_DS_ODIV2] [get_bd_pins xdma_0/sys_clk]"
        )
    else:
        reference_clock = "connect_bd_net [get_bd_pins refclk_buf/IBUF_OUT] [get_bd_pins xdma_0/sys_clk]"
    # CLKREQ# and the link LED are pins some boards have: each port exists
    # where the board's constraints place it, since a port with no pin is
    # one the tools place themselves
    clkreq_cell = board_ports = ""
    if _constrains_port(platform, "pcie_clkreq_l"):
        clkreq_cell = (
            "set clkreq_low [create_bd_cell -type ip -vlnv xilinx.com:ip:xlconstant clkreq_low]\n"
            "set_property -dict [list CONFIG.CONST_VAL {0} CONFIG.CONST_WIDTH {1}] $clkreq_low\n"
        )
        board_ports += (
            "set clkreq_port [create_bd_port -dir O -from 0 -to 0 pcie_clkreq_l]\nconnect_bd_net [get_bd_pins clkreq_low/dout] $clkreq_port\n"
        )
    if _constrains_port(platform, "LED_M2"):
        board_ports += "set led_port [create_bd_port -dir O -from 0 -to 0 LED_M2]\nconnect_bd_net [get_bd_pins xdma_0/user_lnk_up] $led_port\n"
    cells = f"""set xdma_0 [create_bd_cell -type ip -vlnv xilinx.com:ip:xdma xdma_0]
set_property -dict [list \\
{xdma_config} \\
] $xdma_0

set refclk_buf [create_bd_cell -type ip -vlnv xilinx.com:ip:util_ds_buf refclk_buf]
set_property CONFIG.C_BUF_TYPE {{IBUFDSGTE}} $refclk_buf
{clkreq_cell}
make_bd_intf_pins_external [get_bd_intf_pins xdma_0/pcie_mgt]
set_property name pcie_mgt [get_bd_intf_ports pcie_mgt_0]
set pcie_clkin [create_bd_intf_port -mode Slave -vlnv xilinx.com:interface:diff_clock_rtl:1.0 pcie_clkin]
set_property CONFIG.FREQ_HZ {{100000000}} $pcie_clkin
connect_bd_intf_net $pcie_clkin [get_bd_intf_pins refclk_buf/CLK_IN_D]
set pci_reset [create_bd_port -dir I -type rst pci_reset]
set_property CONFIG.POLARITY {{ACTIVE_LOW}} $pci_reset
connect_bd_net $pci_reset [get_bd_pins xdma_0/sys_rst_n]
{board_ports}{reference_clock}
"""
    return _HostBridge(
        name="XDMA",
        clock_name="axi_aclk",
        bram_banner="# DAU MM job shell: XDMA (memory-mapped, the board's proven PCIe personality)\n# with BRAM staging at the stream-job contract addresses.",
        ddr_banner="# DAU MM DDR job shell: XDMA (memory-mapped, the board's proven PCIe\n# personality) with DDR staging behind the memory controller.",
        cells=cells,
        memory_master="xdma_0/M_AXI",
        register_master="xdma_0/M_AXI_LITE",
        memory_space="xdma_0/M_AXI",
        register_space="xdma_0/M_AXI_LITE",
        clock="[get_bd_pins xdma_0/axi_aclk]",
        reset="[get_bd_pins xdma_0/axi_aresetn]",
    )


def _jtag_axi_bridge(masters: JtagAxiMasters) -> _HostBridge:
    """Two JTAG to AXI masters on the board clock: ``jtag_mem`` for the
    memory path and ``jtag_reg`` (AXI4-Lite) for the register aperture. The
    link has no reset pin, so a reset block releases the shell once after
    configuration: its external reset is active low and held high."""
    cells = f"""set board_clk [create_bd_port -dir I -type clk -freq_hz {masters.clock_hz} board_clk]
set jtag_mem [create_bd_cell -type ip -vlnv xilinx.com:ip:jtag_axi jtag_mem]
set jtag_reg [create_bd_cell -type ip -vlnv xilinx.com:ip:jtag_axi jtag_reg]
set_property CONFIG.PROTOCOL {{2}} $jtag_reg
set link_high [create_bd_cell -type ip -vlnv xilinx.com:ip:xlconstant link_high]
set_property -dict [list CONFIG.CONST_VAL {{1}} CONFIG.CONST_WIDTH {{1}}] $link_high
set link_rst [create_bd_cell -type ip -vlnv xilinx.com:ip:proc_sys_reset link_rst]
connect_bd_net [get_bd_pins link_high/dout] [get_bd_pins link_rst/ext_reset_in] [get_bd_pins link_rst/dcm_locked]
connect_bd_net $board_clk [get_bd_pins link_rst/slowest_sync_clk] [get_bd_pins jtag_mem/aclk] [get_bd_pins jtag_reg/aclk]
connect_bd_net [get_bd_pins link_rst/peripheral_aresetn] [get_bd_pins jtag_mem/aresetn] [get_bd_pins jtag_reg/aresetn]
"""
    return _HostBridge(
        name="JTAG",
        clock_name="board clock",
        bram_banner="# DAU MM job shell: JTAG to AXI masters on the board clock\n# with BRAM staging at the stream-job contract addresses.",
        ddr_banner="# DAU MM DDR job shell: JTAG to AXI masters on the board clock\n# with staging behind the memory controller.",
        cells=cells,
        memory_master="jtag_mem/M_AXI",
        register_master="jtag_reg/M_AXI",
        memory_space="jtag_mem/Data",
        register_space="jtag_reg/Data",
        clock="[get_bd_ports board_clk]",
        reset="[get_bd_pins link_rst/peripheral_aresetn]",
    )


def _processor_bridge(processor: ProcessorSystem) -> _HostBridge:
    """The processor system, carrying its COMPLETE configuration, as the
    bridge: the host is the processor's own cores, which reach the register
    aperture through its master port and keep the shared memory as their
    own DDR, so the bridge has no memory master. The shell runs from the
    processor's fabric clock, and a reset block synchronizes the processor's
    fabric reset to it."""
    external = "".join(
        f"make_bd_intf_pins_external [get_bd_intf_pins ps_0/{interface}]\nset_property name {interface} [get_bd_intf_ports {interface}_0]\n"
        for interface in processor.external_interfaces
    )
    cells = f"""set ps_0 [create_bd_cell -type ip -vlnv {processor.vlnv} ps_0]
set_property -dict [list \\
{processor.to_tcl_config()} \\
] $ps_0
{external}set ps_rst [create_bd_cell -type ip -vlnv xilinx.com:ip:proc_sys_reset ps_rst]
connect_bd_net [get_bd_pins ps_0/{processor.clock_pin}] [get_bd_pins ps_0/{processor.register_clock_pin}] [get_bd_pins ps_rst/slowest_sync_clk]
connect_bd_net [get_bd_pins ps_0/{processor.reset_pin}] [get_bd_pins ps_rst/ext_reset_in]
"""
    return _HostBridge(
        name="processor",
        clock_name="fabric clock",
        bram_banner="",
        ddr_banner="# DAU MM DDR job shell: the processor system as the host bridge, with\n# staging in the processor's DDR behind its slave port.",
        cells=cells,
        memory_master=None,
        register_master=f"ps_0/{processor.register_master}",
        memory_space=None,
        register_space="ps_0/Data",
        clock=f"[get_bd_pins ps_0/{processor.clock_pin}]",
        reset="[get_bd_pins ps_rst/peripheral_aresetn]",
        register_base=processor.register_base,
    )


def _mig_7series_controller_tcl(request: MmDdrJobShellRequest) -> str:
    """The 7-series memory controller and the XADC that feeds its
    temperature compensation. Resets follow the proven wiring: ``sys_rst``
    and ``aresetn`` tied high, calibration status on LED_A4."""
    # the XADC rides the host bridge's clock; its DCLK setting follows the
    # link (125 on a Gen1 x4 personality, 250 on a Gen2 x8 one)
    xadc_dclk_mhz = request.platform.host_link.axi_clock_mhz()
    return f"""
# memory controller from the vendored proven configuration; the .prj owns
# the DDR3 and sys_clk pin placement
set mig_0 [create_bd_cell -type ip -vlnv xilinx.com:ip:mig_7series mig_0]
set_property -dict [list \\
    CONFIG.XML_INPUT_FILE "$origin_dir/{request.staged_mig_prj_name}" \\
    CONFIG.RESET_BOARD_INTERFACE {{Custom}} \\
    CONFIG.MIG_DONT_TOUCH_PARAM {{Custom}} \\
    CONFIG.BOARD_MIG_PARAM {{Custom}} \\
] $mig_0

set sys_clk [create_bd_intf_port -mode Slave -vlnv xilinx.com:interface:diff_clock_rtl:1.0 sys_clk]
set_property CONFIG.FREQ_HZ {{{request.platform.memory.mig_reference_clock_hz()}}} $sys_clk
connect_bd_intf_net $sys_clk [get_bd_intf_pins mig_0/SYS_CLK]
make_bd_intf_pins_external [get_bd_intf_pins mig_0/DDR3]
set_property name DDR3 [get_bd_intf_ports DDR3_0]

set mig_high [create_bd_cell -type ip -vlnv xilinx.com:ip:xlconstant mig_high]
set_property -dict [list CONFIG.CONST_VAL {{1}} CONFIG.CONST_WIDTH {{1}}] $mig_high
connect_bd_net [get_bd_pins mig_high/dout] [get_bd_pins mig_0/sys_rst] [get_bd_pins mig_0/aresetn]
set calib_led_port [create_bd_port -dir O LED_A4]
connect_bd_net [get_bd_pins mig_0/init_calib_complete] $calib_led_port

set xadc_0 [create_bd_cell -type ip -vlnv xilinx.com:ip:xadc_wiz xadc_0]
set_property -dict [list \\
    CONFIG.INTERFACE_SELECTION {{Enable_AXI}} \\
    CONFIG.ENABLE_TEMP_BUS {{true}} \\
    CONFIG.DCLK_FREQUENCY {{{xadc_dclk_mhz}}} \\
    CONFIG.ADC_CONVERSION_RATE {{1000}} \\
    CONFIG.ENABLE_RESET {{false}} \\
] $xadc_0
connect_bd_net [get_bd_pins xadc_0/temp_out] [get_bd_pins mig_0/device_temp_i]
"""


def _ddr4_controller_tcl(request: MmDdrJobShellRequest) -> str:
    """The UltraScale DDR4 controller. Its reference clock port carries the
    frequency the controller is configured for. ``sys_rst`` is active high
    and tied low; ``c0_ddr4_aresetn`` comes from a reset block in the
    controller's ``ui_clk`` domain. The calibration LED exists only when the
    constraints place it, and the board's tie-low pins are driven here."""
    ddr4 = request.platform.memory.ddr4
    assert ddr4 is not None, "the caller selects this controller"
    calib_led = ""
    if _places_port(ddr_shell_constraints_xdc(request.platform), "LED_A4"):
        calib_led = """set calib_led_port [create_bd_port -dir O LED_A4]
connect_bd_net [get_bd_pins ddr4_0/c0_init_calib_complete] $calib_led_port
"""
    tie_low = "".join(f"connect_bd_net [get_bd_pins ddr4_low/dout] [create_bd_port -dir O {port}]\n" for port in ddr4.tie_low_ports)
    return f"""
# memory controller from the tier's configuration; the tier's constraints
# own the DDR4 and reference clock pin placement
set ddr4_0 [create_bd_cell -type ip -vlnv xilinx.com:ip:ddr4 ddr4_0]
set_property -dict [list \\
{ddr4.to_tcl_config()} \\
] $ddr4_0

set ddr4_sys_clk [create_bd_intf_port -mode Slave -vlnv xilinx.com:interface:diff_clock_rtl:1.0 ddr4_sys_clk]
set_property CONFIG.FREQ_HZ {{{ddr4.reference_clock_hz()}}} $ddr4_sys_clk
connect_bd_intf_net $ddr4_sys_clk [get_bd_intf_pins ddr4_0/C0_SYS_CLK]
make_bd_intf_pins_external [get_bd_intf_pins ddr4_0/C0_DDR4]
set_property name ddr4 [get_bd_intf_ports C0_DDR4_0]

set ddr4_low [create_bd_cell -type ip -vlnv xilinx.com:ip:xlconstant ddr4_low]
set_property -dict [list CONFIG.CONST_VAL {{0}} CONFIG.CONST_WIDTH {{1}}] $ddr4_low
connect_bd_net [get_bd_pins ddr4_low/dout] [get_bd_pins ddr4_0/sys_rst]
{tie_low}set ddr4_rst [create_bd_cell -type ip -vlnv xilinx.com:ip:proc_sys_reset ddr4_rst]
connect_bd_net [get_bd_pins ddr4_0/c0_ddr4_ui_clk] [get_bd_pins ddr4_rst/slowest_sync_clk]
connect_bd_net [get_bd_pins ddr4_0/c0_ddr4_ui_clk_sync_rst] [get_bd_pins ddr4_rst/ext_reset_in]
connect_bd_net [get_bd_pins ddr4_rst/peripheral_aresetn] [get_bd_pins ddr4_0/c0_ddr4_aresetn]
{calib_led}"""


def _bram_memory_tcl(request: MmDdrJobShellRequest, bridge: _HostBridge) -> str:
    """The shared memory of a board with no memory controller: block RAM
    behind one AXI BRAM controller on the host bridge's clock, as wide as
    the platform's widest tier. The tier's capacity is the mapped range."""
    return f"""
# shared memory in block RAM: the board has no memory controller
set mem_ctrl [create_bd_cell -type ip -vlnv xilinx.com:ip:axi_bram_ctrl mem_ctrl]
set_property -dict [list CONFIG.DATA_WIDTH {{{max(request.platform.width_tiers)}}} CONFIG.SINGLE_PORT_BRAM {{1}}] $mem_ctrl
set mem [create_bd_cell -type ip -vlnv xilinx.com:ip:blk_mem_gen mem]
set_property CONFIG.use_bram_block {{BRAM_Controller}} $mem
connect_bd_intf_net [get_bd_intf_pins mem_ctrl/BRAM_PORTA] [get_bd_intf_pins mem/BRAM_PORTA]
connect_bd_net {bridge.clock} [get_bd_pins mem_ctrl/s_axi_aclk]
connect_bd_net {bridge.reset} [get_bd_pins mem_ctrl/s_axi_aresetn]
"""


def _processor_memory_tcl(request: MmDdrJobShellRequest, bridge: _HostBridge) -> str:
    """The shared memory of a processor bridge: the processor's own DDR,
    behind the slave port the tier names, clocked with the bridge."""
    port = request.platform.memory.processor_port
    assert port is not None, "the caller selects this memory"
    return f"""
# shared memory is the processor's DDR, through its slave port on the bridge's clock
connect_bd_net {bridge.clock} [get_bd_pins ps_0/{port.clock_pin}]
"""


def _placeholder_guard_tcl(platform: PlatformDefinition) -> str:
    """A hard refusal at the top of a placeholder board's project script: the
    project may be generated and inspected, but any build attempt — through
    the task or a bare Vivado invocation — fails fast until the placeholder
    values are measured on hardware and cleared."""
    if not platform.placeholders:
        return ""
    placeholder_list = ", ".join(platform.placeholders)
    return (
        f"# PLACEHOLDER BOARD: {platform.name} carries unmeasured hardware-derived\n"
        f"# values ({placeholder_list}); refuse to build until they are measured\n"
        f"# and cleared from the platform's `placeholders` config.\n"
        f'puts "DAU_MM_JOB_BUILD_FAILED placeholder-platform {platform.name}: {placeholder_list}"\n'
        "exit 1\n"
    )


def _project_preamble_tcl(request, *, banner: str, bridge: _HostBridge) -> str:
    """Shared create_project/add_files/constraints preamble: every shell
    starts from the platform's host bridge."""
    generated_paths = tuple(request.output_root / name for name, _ in request.generated_sources)
    # A core that `include`s a header needs that header IN THE PROJECT, not
    # merely on an include path: Vivado refuses with "Given include File
    # ... needs to be addded to the project in order to use it as an RTL
    # module" and the block design fails at create_bd_cell. Headers are not
    # cores, so they never appear in hdl_sources -- collect them from the
    # directories the sources come from, which is the same rule the OOC
    # synthesis and the verilator benches already follow.
    headers = sorted(
        {header for source in request.hdl_sources for header in source.parent.glob("*.svh")},
        key=lambda path: path.as_posix(),
    )
    sources = " \\\n".join(f'    "{path.as_posix()}"' for path in (*request.hdl_sources, *headers, *generated_paths))
    sv_typing = "\n".join(
        f'set_property file_type SystemVerilog [get_files "{path.as_posix()}"]' for path in request.hdl_sources if path.suffix == ".sv"
    )
    # `is_global_include` is what makes the header visible to every source in
    # the fileset rather than only where an explicit include path reaches.
    header_typing = "\n".join(
        f'set_property file_type "Verilog Header" [get_files "{path.as_posix()}"]\n'
        f'set_property is_global_include true [get_files "{path.as_posix()}"]'
        for path in headers
    )
    if header_typing:
        sv_typing = f"{sv_typing}\n{header_typing}" if sv_typing else header_typing
    return f"""# GENERATED by dau_build.mm_shell — do not edit.
{banner}
{_placeholder_guard_tcl(request.platform)}set origin_dir [file dirname [file normalize [info script]]]

create_project -force project_mm "$origin_dir/project_mm" -part {request.resolved_part}

add_files [list \\
{sources} \\
]
{sv_typing}

add_files -fileset constrs_1 "$origin_dir/constraints.xdc"
set_property PROCESSING_ORDER EARLY [get_files "$origin_dir/constraints.xdc"]

create_bd_design Top

{bridge.cells}
set dau_job [create_bd_cell -type module -reference {request.top_module} {request.top_module}_0]
"""


def _job_clock_domain_tcl(request, bridge: _HostBridge) -> str:
    """The job clock domain, emitted when the platform sets ``job_clock_mhz``:
    an MMCM (clk_wiz) derives the job clock from the host bridge's clock (the
    XDMA's ``axi_aclk``: 7-series has no BUFGCE_DIV and the XDMA offers no
    divided user clock), and proc_sys_reset synchronizes the bridge's reset
    into the job domain. The AXI clock conversion itself happens inside the
    smartconnects (the structure a DDR shell already proves against the
    memory controller's ui_clk)."""
    platform = request.platform
    job_mhz = platform.job_clock_mhz
    axi_mhz = platform.host_link.axi_clock_mhz()
    return f"""
# job clock domain: job logic runs at {job_mhz} MHz behind the {bridge.name}'s
# {axi_mhz} MHz {bridge.clock_name} (platform job_clock_mhz) — MMCM-derived job clock,
# reset synchronized by proc_sys_reset (its ext_reset_in polarity propagates
# from axi_aresetn's ACTIVE_LOW), clock conversion in the smartconnects
set job_clk [create_bd_cell -type ip -vlnv xilinx.com:ip:clk_wiz job_clk]
set_property -dict [list \\
    CONFIG.PRIM_SOURCE {{No_buffer}} \\
    CONFIG.PRIM_IN_FREQ {{{axi_mhz}}} \\
    CONFIG.CLKOUT1_REQUESTED_OUT_FREQ {{{job_mhz}}} \\
    CONFIG.USE_RESET {{false}} \\
] $job_clk
set job_rst [create_bd_cell -type ip -vlnv xilinx.com:ip:proc_sys_reset job_rst]
connect_bd_net {bridge.clock} [get_bd_pins job_clk/clk_in1]
connect_bd_net [get_bd_pins job_clk/clk_out1] [get_bd_pins job_rst/slowest_sync_clk]
connect_bd_net [get_bd_pins job_clk/locked] [get_bd_pins job_rst/dcm_locked]
connect_bd_net {bridge.reset} [get_bd_pins job_rst/ext_reset_in]
"""


def _spi_cfgmem_tcl(platform) -> str:
    """The SPI-flash packaging step for a board that BOOTS FROM FLASH.

    Such a board never comes up from a raw JTAG bitstream write, so the
    shell build has to emit the mcs the flasher writes. The width and rate
    have to be set on the design and the bitstream REGENERATED -- they are
    baked into the bitstream at write time, so a plain bit copied from the
    run directory carries the tool defaults no matter what the flash step
    later does with it.
    """
    if platform.spi_boot_buswidth is None:
        return ""
    rate = platform.spi_boot_configrate
    rate_line = f"set_property BITSTREAM.CONFIG.CONFIGRATE {rate} [current_design]\n" if rate is not None else ""
    return (
        f"set_property BITSTREAM.CONFIG.SPI_BUSWIDTH {platform.spi_boot_buswidth} [current_design]\n"
        f"{rate_line}"
        'write_bitstream -force "$origin_dir/dau_mm_job_spi.bit"\n'
        f"write_cfgmem -format mcs -interface SPIx{platform.spi_boot_buswidth} -size 32 -force "
        '-loadbit "up 0 $origin_dir/dau_mm_job_spi.bit" -file "$origin_dir/dau_mm_job.mcs"\n'
        'puts "DAU_MM_JOB_MCS $origin_dir/dau_mm_job.mcs"\n'
    )


def _lane_swizzle_verify_tcl(lane_placements: tuple[tuple[int, str], ...]) -> str:
    """Post-route verification that every swizzled lane landed on its site."""
    swizzle_pairs = " ".join(f"{lane} {channel}" for lane, channel in lane_placements)
    channel_ref = _gt_channel_ref_name(lane_placements)
    return f"""set routed_lanes [dict create]
foreach cell [get_cells -hierarchical -quiet -filter {{REF_NAME == {channel_ref} || ORIG_REF_NAME == {channel_ref}}}] {{
    if {{[regexp {{pipe_lane\\[(\\d+)\\]}} $cell -> lane]}} {{
        dict set routed_lanes $lane [get_property LOC $cell]
    }}
}}
foreach {{lane channel}} {{{swizzle_pairs}}} {{
    if {{![dict exists $routed_lanes $lane] || [dict get $routed_lanes $lane] != $channel}} {{
        puts "DAU_MM_JOB_BUILD_FAILED lane $lane misplaced (expected $channel)"
        exit 1
    }}
}}
puts "lane swizzle verified"

"""


def _build_postamble_tcl(request) -> str:
    """Shared validate/synthesize/implement/verify-swizzle/bitstream tail.
    The lane-swizzle hook and its post-route verification are emitted only
    when the platform declares lane placements."""
    placements = request.platform.lane_placements
    hook_line = 'set_property STEPS.OPT_DESIGN.TCL.PRE "$origin_dir/gt_lane_swizzle.tcl" [get_runs impl_1]\n' if placements else ""
    if request.impl_strategy is not None:
        # before the step overrides below: setting a strategy resets every step property
        hook_line = f'set_property strategy "{request.impl_strategy}" [get_runs impl_1]\n' + hook_line
    if request.post_route_phys_opt:
        hook_line += "set_property STEPS.POST_ROUTE_PHYS_OPT_DESIGN.IS_ENABLED true [get_runs impl_1]\n"
    # A board whose resident path is SPI flash needs the mcs the flasher
    # actually writes, and the bitstream has to carry the SPI width/rate
    # BEFORE it is generated -- a raw JTAG write of a plain bitstream never
    # boots such a board. Driven by the platform fact, never hand-run.
    spi_block = _spi_cfgmem_tcl(request.platform)
    verify_block = _lane_swizzle_verify_tcl(placements) if placements else ""
    return f"""validate_bd_design
save_bd_design

make_wrapper -files [get_files [get_property FILE_NAME [get_bd_designs Top]]] -top
add_files -norecurse "$origin_dir/project_mm/project_mm.gen/sources_1/bd/Top/hdl/Top_wrapper.v"
set_property top Top_wrapper [current_fileset]
update_compile_order -fileset sources_1

launch_runs synth_1 -jobs {request.jobs}
wait_on_run synth_1
if {{[get_property PROGRESS [get_runs synth_1]] != "100%"}} {{
    puts "DAU_MM_JOB_BUILD_FAILED synthesis"
    exit 1
}}

{hook_line}launch_runs impl_1 -to_step write_bitstream -jobs {request.jobs}
wait_on_run impl_1
if {{[get_property PROGRESS [get_runs impl_1]] != "100%"}} {{
    puts "DAU_MM_JOB_BUILD_FAILED implementation"
    exit 1
}}
open_run impl_1
report_utilization -file "$origin_dir/utilization_mm.rpt"
report_timing_summary -file "$origin_dir/timing_mm.rpt"

{verify_block}set wns [get_property SLACK [get_timing_paths -max_paths 1 -nworst 1 -setup]]
file copy -force "$origin_dir/project_mm/project_mm.runs/impl_1/Top_wrapper.bit" "$origin_dir/dau_mm_job.bit"
if {{![string is double -strict $wns] || $wns < 0}} {{
    puts "DAU_MM_JOB_BUILD_TIMING_FAILED wns=$wns"
    exit 1
}}
{spi_block}
puts "DAU_MM_JOB_BUILD_OK wns=$wns"
exit 0
"""


def mm_ddr_job_shell_project_tcl(request: MmDdrJobShellRequest) -> str:
    """Full batch-mode project script for the DDR-staged job shell: the MM
    shell's XDMA personality with the staging BRAMs replaced by the memory
    tier's controller (a 7-series MIG from its vendored .prj, or an
    UltraScale DDR4 controller from the tier's configuration). The XDMA
    memory path and the job top's AXI4 master share the controller through
    one smartconnect that also bridges into the controller's ui_clk
    domain."""
    # re-run the tier gate here: model_copy(update=) skips validators, so a
    # copied request could otherwise carry a width the platform refuses
    request.check_width_tier()
    bridge = _host_bridge(request.platform)
    preamble = _project_preamble_tcl(request, banner=bridge.ddr_banner, bridge=bridge)
    convert = request.platform.job_clock_mhz is not None
    job_domain = _job_clock_domain_tcl(request, bridge) if convert else ""
    memory_clk: str | None
    if request.platform.memory.ddr4 is not None:
        controller = _ddr4_controller_tcl(request)
        memory_axi, memory_clk, memory_seg = "ddr4_0/C0_DDR4_S_AXI", "ddr4_0/c0_ddr4_ui_clk", "ddr4_0/C0_DDR4_MEMORY_MAP/C0_DDR4_ADDRESS_BLOCK"
        xadc = False
    elif request.platform.memory.technology == "bram":
        controller = _bram_memory_tcl(request, bridge)
        memory_axi, memory_clk, memory_seg = "mem_ctrl/S_AXI", None, "mem_ctrl/S_AXI/Mem0"
        xadc = False
    elif (port := request.platform.memory.processor_port) is not None:
        controller = _processor_memory_tcl(request, bridge)
        memory_axi, memory_clk, memory_seg = f"ps_0/{port.interface}", None, f"ps_0/{port.segment}"
        xadc = False
    else:
        controller = _mig_7series_controller_tcl(request)
        memory_axi, memory_clk, memory_seg = "mig_0/S_AXI", "mig_0/ui_clk", "mig_0/memmap/memaddr"
        xadc = True
    # the smartconnect's clocks: the bridge's, the memory controller's when
    # it has its own, and the job's when it is converted
    memory_clk_connect = f"connect_bd_net [get_bd_pins {memory_clk}] [get_bd_pins smc/aclk1]" if memory_clk else ""
    job_clk_index = 2 if memory_clk else 1
    smc_clocks = str(job_clk_index + 1 if convert else job_clk_index)
    # the job master(s) after the bridge's memory master, when it has one:
    # one shared M_AXI at 64, split read/write at wider tiers
    job_masters = ("M_AXI",) if request.data_width == 64 else ("M_AXI_R", "M_AXI_W")
    first_job_si = 0 if bridge.memory_master is None else 1
    smc_num_si = str(first_job_si + len(job_masters))
    job_master_connects = "\n".join(
        f"connect_bd_intf_net [get_bd_intf_pins {request.top_module}_0/{master}] [get_bd_intf_pins smc/S{first_job_si + index:02d}_AXI]"
        for index, master in enumerate(job_masters)
    )
    if bridge.memory_master is None:
        smc_comment = "# one memory-side smartconnect: the job master(s) alone, since the host\n# reaches this memory as its own"
        bridge_memory_connect = bridge_memory_assign = ""
    else:
        smc_comment = (
            f"# one memory-side smartconnect: {bridge.name} (128-bit) and the job master (64-bit)\n"
            "# into the controller's 128-bit S_AXI, bridging 125 MHz -> ui_clk"
        )
        bridge_memory_connect = f"connect_bd_intf_net [get_bd_intf_pins {bridge.memory_master}] [get_bd_intf_pins smc/S00_AXI]\n"
        bridge_memory_assign = (
            f"assign_bd_address -offset 0x00000000 -range 0x{request.ddr_bytes:08X} "
            f"-target_address_space [get_bd_addr_spaces {bridge.memory_space}] [get_bd_addr_segs {memory_seg}] -force\n"
        )
    _assign = (
        "assign_bd_address -offset 0x00000000 -range 0x{bytes:08X} "
        "-target_address_space [get_bd_addr_spaces {top}_0/{space}] [get_bd_addr_segs {seg}] -force"
    )
    if request.data_width == 64:
        job_master_addr_assigns = _assign.format(bytes=request.ddr_bytes, top=request.top_module, space="M_AXI", seg=memory_seg)
    else:
        job_master_addr_assigns = "\n".join(
            _assign.format(bytes=request.ddr_bytes, top=request.top_module, space=space, seg=memory_seg) for space in ("M_AXI_R", "M_AXI_W")
        )
    smc_lite_config = f"CONFIG.NUM_SI {{1}} CONFIG.NUM_MI {{{2 if xadc else 1}}}" + (" CONFIG.NUM_CLKS {2}" if convert else "")
    xadc_lite = "connect_bd_intf_net [get_bd_intf_pins smc_lite/M01_AXI] [get_bd_intf_pins xadc_0/s_axi_lite]\n" if xadc else ""
    xadc_clk_sink = " [get_bd_pins xadc_0/s_axi_aclk]" if xadc else ""
    xadc_rst_sink = " [get_bd_pins xadc_0/s_axi_aresetn]" if xadc else ""
    xadc_assign = (
        f"assign_bd_address -offset 0x{request.xadc_window_offset:08X} -range 0x00010000 "
        f"-target_address_space [get_bd_addr_spaces {bridge.register_space}] [get_bd_addr_segs xadc_0/s_axi_lite/*] -force\n"
        if xadc
        else ""
    )
    top_clk_sink = "" if convert else f" \\\n    [get_bd_pins {request.top_module}_0/s_axi_aclk]"
    top_rst_sink = "" if convert else f" \\\n    [get_bd_pins {request.top_module}_0/s_axi_aresetn]"
    job_wiring = (
        (
            f"connect_bd_net [get_bd_pins job_clk/clk_out1] [get_bd_pins smc/aclk{job_clk_index}] [get_bd_pins smc_lite/aclk1] "
            f"[get_bd_pins {request.top_module}_0/s_axi_aclk]\n"
            f"connect_bd_net [get_bd_pins job_rst/peripheral_aresetn] [get_bd_pins {request.top_module}_0/s_axi_aresetn]\n"
        )
        if convert
        else ""
    )
    staging = f"""{job_domain}{controller}
{smc_comment}
set smc [create_bd_cell -type ip -vlnv xilinx.com:ip:smartconnect smc]
set_property -dict [list CONFIG.NUM_SI {{{smc_num_si}}} CONFIG.NUM_MI {{1}} CONFIG.NUM_CLKS {{{smc_clocks}}}] $smc
{bridge_memory_connect}{job_master_connects}
connect_bd_intf_net [get_bd_intf_pins smc/M00_AXI] [get_bd_intf_pins {memory_axi}]

# the proven shell routes M_AXI_LITE through an interconnect, never directly
# into a register block; smc_lite mirrors that (pipelined, spec-strict
# handshakes between the {bridge.name} AXI-Lite master and the module reference)
set smc_lite [create_bd_cell -type ip -vlnv xilinx.com:ip:smartconnect smc_lite]
set_property -dict [list {smc_lite_config}] $smc_lite
connect_bd_intf_net [get_bd_intf_pins {bridge.register_master}] [get_bd_intf_pins smc_lite/S00_AXI]
connect_bd_intf_net [get_bd_intf_pins smc_lite/M00_AXI] [get_bd_intf_pins {request.top_module}_0/S_AXI]
{xadc_lite}
connect_bd_net {bridge.clock} \\
    [get_bd_pins smc/aclk] [get_bd_pins smc_lite/aclk]{xadc_clk_sink}{top_clk_sink}
{memory_clk_connect}
connect_bd_net {bridge.reset} \\
    [get_bd_pins smc/aresetn] [get_bd_pins smc_lite/aresetn]{xadc_rst_sink}{top_rst_sink}
{job_wiring}
{bridge_memory_assign}{job_master_addr_assigns}
assign_bd_address -offset 0x{bridge.register_base + request.register_window_offset:08X} -range 0x00001000 -target_address_space [get_bd_addr_spaces {bridge.register_space}] [get_bd_addr_segs {request.top_module}_0/S_AXI/*] -force
{xadc_assign}
"""
    return preamble + staging + _build_postamble_tcl(request)


def write_mm_ddr_job_shell_artifacts(request: MmDdrJobShellRequest) -> tuple[Path, ...]:
    """Write the caller-generated sources, the vendored MIG .prj when the
    memory tier names one, project Tcl, constraints, and swizzle hook into
    ``request.output_root``; returns the written paths."""
    request.output_root.mkdir(parents=True, exist_ok=True)
    written = []

    for name, text in request.generated_sources:
        path = request.output_root / name
        path.write_text(text)
        written.append(path)

    if request.platform.memory.mig_prj_xml:
        prj_path = request.output_root / request.staged_mig_prj_name
        prj_path.write_text(request.platform.memory.mig_prj_xml)
        written.append(prj_path)

    for name, text in _shell_script_files(request, constraints=ddr_shell_constraints_xdc(request.platform)):
        path = request.output_root / name
        path.write_text(text)
        written.append(path)
    return tuple(written)


def _shell_script_files(request, *, constraints: str) -> tuple[tuple[str, str], ...]:
    """The project script, constraints, and (when the platform swizzles
    lanes) the swizzle hook, as (name, text) pairs."""
    project_tcl = mm_ddr_job_shell_project_tcl(request) if isinstance(request, MmDdrJobShellRequest) else mm_job_shell_project_tcl(request)
    files = [("build_mm_job.tcl", project_tcl), ("constraints.xdc", constraints)]
    if request.platform.lane_placements:
        files.append(("gt_lane_swizzle.tcl", gt_lane_swizzle_hook_tcl(request.platform.lane_placements)))
    return tuple(files)


def mm_job_shell_project_tcl(request: MmJobShellRequest) -> str:
    """Full batch-mode project script: create project, build the XDMA MM BD
    with BRAM staging at the register-contract addresses, synthesize and
    implement with the swizzle hook, verify post-route, emit the bitstream."""
    bridge = _host_bridge(request.platform)
    preamble = _project_preamble_tcl(request, banner=bridge.bram_banner, bridge=bridge)
    convert = request.platform.job_clock_mhz is not None
    job_domain = _job_clock_domain_tcl(request, bridge) if convert else ""
    smc_lite_config = "CONFIG.NUM_SI {1} CONFIG.NUM_MI {1} CONFIG.NUM_CLKS {2}" if convert else "CONFIG.NUM_SI {1} CONFIG.NUM_MI {1}"
    top_clk_sink = "" if convert else f" \\\n    [get_bd_pins {request.top_module}_0/s_axi_aclk]"
    top_rst_sink = "" if convert else f" \\\n    [get_bd_pins {request.top_module}_0/s_axi_aresetn]"
    job_wiring = (
        (
            f"connect_bd_net [get_bd_pins job_clk/clk_out1] [get_bd_pins smc_lite/aclk1] [get_bd_pins {request.top_module}_0/s_axi_aclk]\n"
            f"connect_bd_net [get_bd_pins job_rst/peripheral_aresetn] [get_bd_pins {request.top_module}_0/s_axi_aresetn]\n"
        )
        if convert
        else ""
    )
    axi_bits = request.platform.host_link.axi_data_bits()
    staging = f"""{job_domain}
set bram_ctrl_in [create_bd_cell -type ip -vlnv xilinx.com:ip:axi_bram_ctrl bram_ctrl_in]
set_property -dict [list CONFIG.DATA_WIDTH {{64}} CONFIG.SINGLE_PORT_BRAM {{1}}] $bram_ctrl_in
set bram_ctrl_out [create_bd_cell -type ip -vlnv xilinx.com:ip:axi_bram_ctrl bram_ctrl_out]
set_property -dict [list CONFIG.DATA_WIDTH {{64}} CONFIG.SINGLE_PORT_BRAM {{1}}] $bram_ctrl_out
set mem_in [create_bd_cell -type ip -vlnv xilinx.com:ip:blk_mem_gen mem_in]
set_property -dict [list CONFIG.Memory_Type {{True_Dual_Port_RAM}} CONFIG.use_bram_block {{BRAM_Controller}} CONFIG.Enable_B {{Use_ENB_Pin}}] $mem_in
set mem_out [create_bd_cell -type ip -vlnv xilinx.com:ip:blk_mem_gen mem_out]
set_property -dict [list CONFIG.Memory_Type {{True_Dual_Port_RAM}} CONFIG.use_bram_block {{BRAM_Controller}} CONFIG.Enable_B {{Use_ENB_Pin}}] $mem_out

connect_bd_intf_net [get_bd_intf_pins bram_ctrl_in/BRAM_PORTA] [get_bd_intf_pins mem_in/BRAM_PORTA]
connect_bd_intf_net [get_bd_intf_pins {request.top_module}_0/BRAM_IN] [get_bd_intf_pins mem_in/BRAM_PORTB]
connect_bd_intf_net [get_bd_intf_pins bram_ctrl_out/BRAM_PORTA] [get_bd_intf_pins mem_out/BRAM_PORTA]
connect_bd_intf_net [get_bd_intf_pins {request.top_module}_0/BRAM_OUT] [get_bd_intf_pins mem_out/BRAM_PORTB]

set smc [create_bd_cell -type ip -vlnv xilinx.com:ip:smartconnect smc]
set_property -dict [list CONFIG.NUM_SI {{1}} CONFIG.NUM_MI {{2}}] $smc
set dw_in [create_bd_cell -type ip -vlnv xilinx.com:ip:axi_dwidth_converter dw_in]
set_property -dict [list CONFIG.SI_DATA_WIDTH {{{axi_bits}}} CONFIG.MI_DATA_WIDTH {{64}}] $dw_in
set dw_out [create_bd_cell -type ip -vlnv xilinx.com:ip:axi_dwidth_converter dw_out]
set_property -dict [list CONFIG.SI_DATA_WIDTH {{{axi_bits}}} CONFIG.MI_DATA_WIDTH {{64}}] $dw_out
connect_bd_intf_net [get_bd_intf_pins {bridge.memory_master}] [get_bd_intf_pins smc/S00_AXI]
connect_bd_intf_net [get_bd_intf_pins smc/M00_AXI] [get_bd_intf_pins dw_in/S_AXI]
connect_bd_intf_net [get_bd_intf_pins dw_in/M_AXI] [get_bd_intf_pins bram_ctrl_in/S_AXI]
connect_bd_intf_net [get_bd_intf_pins smc/M01_AXI] [get_bd_intf_pins dw_out/S_AXI]
connect_bd_intf_net [get_bd_intf_pins dw_out/M_AXI] [get_bd_intf_pins bram_ctrl_out/S_AXI]

# the proven shell routes M_AXI_LITE through an interconnect, never directly
# into a register block; smc_lite mirrors that (pipelined, spec-strict
# handshakes between the {bridge.name} AXI-Lite master and the module reference)
set smc_lite [create_bd_cell -type ip -vlnv xilinx.com:ip:smartconnect smc_lite]
set_property -dict [list {smc_lite_config}] $smc_lite
connect_bd_intf_net [get_bd_intf_pins {bridge.register_master}] [get_bd_intf_pins smc_lite/S00_AXI]
connect_bd_intf_net [get_bd_intf_pins smc_lite/M00_AXI] [get_bd_intf_pins {request.top_module}_0/S_AXI]

connect_bd_net {bridge.clock} \\
    [get_bd_pins smc/aclk] [get_bd_pins smc_lite/aclk] [get_bd_pins bram_ctrl_in/s_axi_aclk] [get_bd_pins bram_ctrl_out/s_axi_aclk] \\
    [get_bd_pins dw_in/s_axi_aclk] [get_bd_pins dw_out/s_axi_aclk]{top_clk_sink}
connect_bd_net {bridge.reset} \\
    [get_bd_pins smc/aresetn] [get_bd_pins smc_lite/aresetn] [get_bd_pins bram_ctrl_in/s_axi_aresetn] [get_bd_pins bram_ctrl_out/s_axi_aresetn] \\
    [get_bd_pins dw_in/s_axi_aresetn] [get_bd_pins dw_out/s_axi_aresetn]{top_rst_sink}
{job_wiring}
assign_bd_address -offset 0x{request.input_buffer_address:08X} -range 0x{request.input_bram_bytes:08X} -target_address_space [get_bd_addr_spaces {bridge.memory_space}] [get_bd_addr_segs bram_ctrl_in/S_AXI/*] -force
assign_bd_address -offset 0x{request.output_buffer_address:08X} -range 0x{request.output_bram_bytes:08X} -target_address_space [get_bd_addr_spaces {bridge.memory_space}] [get_bd_addr_segs bram_ctrl_out/S_AXI/*] -force
assign_bd_address -offset 0x{request.register_window_offset:08X} -range 0x00001000 -target_address_space [get_bd_addr_spaces {bridge.register_space}] [get_bd_addr_segs {request.top_module}_0/S_AXI/*] -force

"""
    return preamble + staging + _build_postamble_tcl(request)


def write_mm_job_shell_artifacts(request: MmJobShellRequest) -> tuple[Path, ...]:
    """Write the caller-generated sources, project Tcl, constraints, and
    swizzle hook into ``request.output_root``; returns the written paths."""
    request.output_root.mkdir(parents=True, exist_ok=True)
    written = []

    for name, text in request.generated_sources:
        path = request.output_root / name
        path.write_text(text)
        written.append(path)

    for name, text in _shell_script_files(request, constraints=shell_constraints_xdc(request.platform)):
        path = request.output_root / name
        path.write_text(text)
        written.append(path)
    return tuple(written)
