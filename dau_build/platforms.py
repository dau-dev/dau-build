"""Platform definitions: boards as data.

A ``PlatformDefinition`` captures what a build needs to know about a target
board that is not the design itself — the FPGA part, the host link (with its
XDMA personality), the memory system, constraints, the programming method —
plus a resource budget in the same units as dau-core's ``ResourceEnvelope``
(LUT/FF/BRAM36/DSP). ``fits()`` checks a composition's estimated resources
against that budget before the design is built.

These are ``ccflow.BaseModel`` (pydantic) models, selected and composed
through the ``platform`` hydra config group like the task tree — validation,
serialization, and CLI field overrides come from pydantic, not hand-rolled.

The resource input to ``fits()`` is duck-typed (any object exposing
``lut``/``ff``/``bram36``/``dsp`` — dau-core's ``ResourceEnvelope`` does)
so this public module never imports the private core, respecting the
public/private wall.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from types import MappingProxyType
from typing import Literal, Protocol, get_args

from ccflow import BaseModel
from pydantic import ConfigDict, Field, field_serializer, field_validator, model_validator

from dau_build.programmers import Programmer

_PCIE_LANE_WIDTHS = (1, 2, 4, 8, 16)

# the memory-read widths (bits) a shell can be built at: a platform's
# width_tiers, a request's data_width and the walker's DATA_WIDTH all take one
WidthTier = Literal[64, 128, 256, 512]
WIDTH_TIERS: tuple[WidthTier, ...] = get_args(WidthTier)
_PCI_ID = re.compile(r"[0-9a-fA-F]{4}:[0-9a-fA-F]{4}")
_BDF = re.compile(r"[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]")
_ARGV_TOKEN = re.compile(r"[A-Za-z0-9_./=:,+@-]+")


class XdmaPersonality(BaseModel):
    """The XDMA endpoint's complete set of ``value_src=user`` XCI
    parameters, applied verbatim — a board bring-up proved a hand-picked
    subset leaves the core memory-dead (BARs enumerate, reads all ones), so
    the personality is the *complete* customization. ``to_tcl_config``
    emits the Vivado ``CONFIG.*`` block the shell project Tcl is built with;
    keeping it here (not inline in the shell generator) makes it reusable
    across platforms."""

    model_config = ConfigDict(frozen=True)

    params: Mapping[str, str] = Field(default_factory=lambda: MappingProxyType({}))

    @field_validator("params")
    @classmethod
    def _freeze_params(cls, value: Mapping[str, str]) -> Mapping[str, str]:
        return MappingProxyType(dict(value))

    @field_serializer("params")
    def _serialize_params(self, value: Mapping[str, str]) -> dict[str, str]:
        return dict(value)

    def to_tcl_config(self, *, indent: str = "    ") -> str:
        return " \\\n".join(f"{indent}CONFIG.{key} {{{value}}}" for key, value in self.params.items())

    def link_width(self) -> int:
        """PCIe lane count from ``pl_link_cap_max_link_width`` (``"X4"`` →
        ``4``) — one source for the endpoint's lane configuration."""
        width = self.params.get("pl_link_cap_max_link_width", "")
        if not width.upper().startswith("X") or not width[1:].isdigit():
            raise ValueError(f"cannot parse pcie lane width from personality: {width!r}")
        return int(width[1:])

    def axi_data_bits(self) -> int:
        """The width of the endpoint's AXI data buses from ``axi_data_width``
        (``"128_bit"`` → ``128``): what a shell converts down from on the way
        to its staging memories."""
        width = self.params.get("axi_data_width", "")
        bits = width.removesuffix("_bit")
        if not bits.isdigit():
            raise ValueError(f"cannot parse axi data width from personality axi_data_width: {width!r}")
        return int(bits)

    def axi_clock_mhz(self) -> int:
        """The XDMA ``axi_aclk`` frequency in MHz from ``axisten_freq`` —
        the clock the endpoint presents its AXI interfaces on (125 for a
        Gen2 x4 personality; the IP forces 250 at Gen2 x8/128-bit)."""
        freq = self.params.get("axisten_freq", "")
        if not freq.isdigit():
            raise ValueError(f"cannot parse axi clock from personality axisten_freq: {freq!r}")
        return int(freq)


class ResourceBudget(BaseModel):
    """Placeable capacity of a platform, in ``ResourceEnvelope`` units.

    ``lutram`` is how many of the LUTs can be distributed RAM, ``uram`` the
    UltraRAM blocks, and ``dsp_multiplier_bits`` the signed operand widths
    of one DSP slice. They are facts of the part that a model sizing a
    design before it has cores needs, so a platform states them and no
    code keeps a table of parts."""

    model_config = ConfigDict(frozen=True)

    lut: int
    ff: int
    bram36: float
    dsp: int
    lutram: int | None = None
    uram: int = 0
    dsp_multiplier_bits: tuple[int, int] | None = None

    @field_validator("lut", "ff", "bram36", "dsp")
    @classmethod
    def _positive(cls, value: float, info) -> float:
        if value <= 0:
            raise ValueError(f"resource budget {info.field_name} must be positive")
        return value

    @field_validator("lutram", "uram")
    @classmethod
    def _nonnegative(cls, value: int | None, info) -> int | None:
        if value is not None and value < 0:
            raise ValueError(f"resource budget {info.field_name} must be non-negative")
        return value

    @field_validator("dsp_multiplier_bits")
    @classmethod
    def _positive_operands(cls, value: tuple[int, int] | None) -> tuple[int, int] | None:
        if value is not None and min(value) <= 0:
            raise ValueError("dsp_multiplier_bits must be two positive widths")
        return value


class JtagAxiMasters(BaseModel):
    """The bridge of a board with no PCIe endpoint: the vendor's JTAG to AXI
    master (``xilinx.com:ip:jtag_axi``), reached over the programming cable
    through the vendor's hardware server. A shell instantiates two, one for
    the memory path and one for the register aperture, so the two keep the
    separate address spaces a PCIe endpoint's BARs give them.

    Both run from the board's oscillator: ``clock_hz`` is its frequency, and
    the board's constraints place its pin on the ``board_clk`` port and
    declare the clock. The link moves kilobytes a second, so a board with
    this bridge demonstrates a design and does not race a host with it."""

    model_config = ConfigDict(frozen=True)

    clock_hz: int = Field(gt=0)

    @field_validator("clock_hz")
    @classmethod
    def _whole_megahertz(cls, value: int) -> int:
        if value % 1_000_000:
            raise ValueError(f"clock_hz must be a whole number of MHz, got {value}")
        return value


class ProcessorSystem(BaseModel):
    """The bridge of a board whose host is its own processor: the vendor's
    processor-system IP (``vlnv``), configured by ``params`` (its
    ``CONFIG.*`` properties, applied verbatim: DDR part and timing, MIO,
    clocks, which AXI ports exist). The host reaches the register aperture
    through the master port ``register_master`` at ``register_base`` in
    the processor's address map, and the job reaches the processor's DDR
    through a slave port the memory tier names (``StorageTier.processor_port``),
    so no host master writes memory from the fabric.

    The shell runs from the processor's fabric clock ``clock_pin``, which
    ``params`` set to ``clock_hz``, and from its reset ``reset_pin``. The IPs
    name their pins differently, so the pins are data too. The processor's
    DDR and boot pins are fixed, and ``external_interfaces`` names the
    interfaces the IP still wants as block design ports."""

    model_config = ConfigDict(frozen=True)

    vlnv: str = Field(min_length=1)
    params: Mapping[str, str]
    clock_hz: int = Field(gt=0)
    clock_pin: str = Field(min_length=1)
    reset_pin: str = Field(min_length=1)
    register_master: str = Field(min_length=1)
    register_clock_pin: str = Field(min_length=1)
    register_base: int = Field(ge=0)
    external_interfaces: tuple[str, ...] = ()

    @field_validator("params")
    @classmethod
    def _freeze_params(cls, value: Mapping[str, str]) -> Mapping[str, str]:
        if not value:
            raise ValueError("a processor system needs its CONFIG parameters")
        return MappingProxyType(dict(value))

    @field_serializer("params")
    def _serialize_params(self, value: Mapping[str, str]) -> dict[str, str]:
        return dict(value)

    @field_validator("clock_hz")
    @classmethod
    def _whole_megahertz(cls, value: int) -> int:
        if value % 1_000_000:
            raise ValueError(f"clock_hz must be a whole number of MHz, got {value}")
        return value

    def to_tcl_config(self, *, indent: str = "    ") -> str:
        return " \\\n".join(f"{indent}CONFIG.{key} {{{value}}}" for key, value in self.params.items())


class HostLink(BaseModel):
    """The host interface. A link carries its bridge one of three ways: an
    ``xdma_personality`` with the ``pcie_lanes`` of a PCIe endpoint, the
    ``jtag_axi`` masters of a board that has none, or the ``processor`` of a
    board whose own processor is the host.

    ``pcie_lanes`` is the endpoint's electrical width;
    ``expected_link_width``/``expected_link_speed_gts`` are what the link
    actually trains at on the host it sits in (a Thunderbolt enclosure can
    negotiate x2 for an X4 personality) — bring-up checks compare
    against these, not the electrical maximum."""

    model_config = ConfigDict(frozen=True)

    interface: str
    pcie_lanes: int | None = None
    xdma_personality: XdmaPersonality = Field(default_factory=XdmaPersonality)
    jtag_axi: JtagAxiMasters | None = None
    processor: ProcessorSystem | None = None
    # an UltraScale endpoint takes the reference clock twice: its
    # transceivers on ``sys_clk_gt`` from the buffer's output and its logic
    # on ``sys_clk`` from the buffer's ODIV2. A 7-series endpoint has the one
    # ``sys_clk``
    split_reference_clock: bool = False
    expected_link_width: int | None = None
    expected_link_speed_gts: float | None = None
    # measured on the host the board sits in, so set by the board-on-host
    # option: below ``dma_knee_bytes`` a transfer is dominated by per-call
    # overhead rather than the link rate, ``job_tail_seconds`` is a job's
    # setup plus the tail an overlapped runner cannot hide, and
    # ``h2c_bytes_per_s`` is the host-to-card rate of a large transfer. A
    # board whose processor is the host states them itself
    dma_knee_bytes: int | None = None
    job_tail_seconds: float | None = None
    h2c_bytes_per_s: int | None = None

    @model_validator(mode="after")
    def _one_bridge(self) -> HostLink:
        others = [bridge for bridge in (self.jtag_axi, self.processor) if bridge is not None]
        if not others:
            if self.pcie_lanes is None:
                raise ValueError("a host link needs pcie_lanes, or the jtag_axi masters or processor of a board with no PCIe endpoint")
        elif len(others) > 1 or self.pcie_lanes is not None or self.xdma_personality.params:
            raise ValueError("a host link carries one bridge: a PCIe endpoint (pcie_lanes, xdma_personality), jtag_axi masters or a processor")
        return self

    def axi_clock_mhz(self) -> int:
        """The clock the bridge presents its AXI interfaces on: the board
        oscillator of JTAG masters, the processor's fabric clock, else the
        endpoint's ``axi_aclk``."""
        if self.jtag_axi is not None:
            return self.jtag_axi.clock_hz // 1_000_000
        if self.processor is not None:
            return self.processor.clock_hz // 1_000_000
        return self.xdma_personality.axi_clock_mhz()

    def axi_data_bits(self) -> int:
        """The width of the bridge's memory-path AXI data bus: a JTAG
        master's 32 bits (the IP's default), else the endpoint's."""
        if self.jtag_axi is not None:
            return 32
        return self.xdma_personality.axi_data_bits()

    @field_validator("dma_knee_bytes", "h2c_bytes_per_s")
    @classmethod
    def _positive_when_set(cls, value: int | None, info) -> int | None:
        if value is not None and value <= 0:
            raise ValueError(f"{info.field_name} must be positive when set")
        return value

    @field_validator("job_tail_seconds")
    @classmethod
    def _finite_tail(cls, value: float | None) -> float | None:
        if value is not None and not (value >= 0 and value != float("inf")):
            raise ValueError("job_tail_seconds must be finite and non-negative when set")
        return value

    @field_validator("interface")
    @classmethod
    def _interface_nonempty(cls, value: str) -> str:
        if not value:
            raise ValueError("host link interface must be non-empty")
        return value

    @field_validator("pcie_lanes")
    @classmethod
    def _valid_lane_width(cls, value: int | None) -> int | None:
        if value is not None and value not in _PCIE_LANE_WIDTHS:
            raise ValueError(f"pcie_lanes must be one of {_PCIE_LANE_WIDTHS}, got {value}")
        return value

    @field_validator("expected_link_width")
    @classmethod
    def _valid_expected_width(cls, value: int | None) -> int | None:
        if value is not None and value not in _PCIE_LANE_WIDTHS:
            raise ValueError(f"expected_link_width must be one of {_PCIE_LANE_WIDTHS}, got {value}")
        return value

    @field_validator("expected_link_speed_gts")
    @classmethod
    def _valid_expected_speed(cls, value: float | None) -> float | None:
        if value is not None and value <= 0:
            raise ValueError("expected_link_speed_gts must be positive when set")
        return value


class PlatformCalibration(BaseModel):
    """Design-point tuning measured on one board, and when.

    Pricing reads these instead of carrying one board's A/B results as
    defaults for every board. Each value is optional: a board states what it
    has measured, and a value it has not is priced untuned (one lane, no
    overlap, the 64-bit front) with an audit note, never borrowed from
    another board.

    ``proven_lane_count`` is the key-masked fan-out width that closed timing
    and measured faster; ``overlap_batches`` the staging depth that hid the
    job tail best; ``wide_front_out_width`` the front unpacker's measured
    output width. ``measured_on`` is the ISO date of the measurements.
    """

    model_config = ConfigDict(frozen=True)

    measured_on: str
    proven_lane_count: int | None = None
    overlap_batches: int | None = None
    wide_front_out_width: int | None = None

    @field_validator("measured_on")
    @classmethod
    def _iso_date(cls, value: str) -> str:
        import datetime

        datetime.date.fromisoformat(value)
        return value

    @field_validator("proven_lane_count")
    @classmethod
    def _power_of_two_lanes(cls, value: int | None) -> int | None:
        # the key-mask dispatcher routes to a power of two
        if value is not None and (value < 1 or value & (value - 1)):
            raise ValueError(f"proven_lane_count must be a power of two, got {value}")
        return value

    @field_validator("overlap_batches")
    @classmethod
    def _positive_batches(cls, value: int | None) -> int | None:
        if value is not None and value < 1:
            raise ValueError(f"overlap_batches must be at least 1, got {value}")
        return value

    @field_validator("wide_front_out_width")
    @classmethod
    def _front_width(cls, value: int | None) -> int | None:
        if value is not None and (value < 64 or value % 64):
            raise ValueError(f"wide_front_out_width must be a multiple of 64 bits, got {value}")
        return value


StorageTechnology = Literal["bram", "ddr", "spi-flash", "nvme", "sata"]
StorageAccess = Literal["owned", "shared"]


class ProcessorPort(BaseModel):
    """The processor's DDR as a tier's controller: the slave port of the
    link's ``ProcessorSystem`` that the job's masters reach it through
    (``interface``, clocked on ``clock_pin``), and the address segment of
    the DDR behind that port (``segment``, relative to the processor cell).
    The host sees the same DDR as its own memory."""

    model_config = ConfigDict(frozen=True)

    interface: str = Field(min_length=1)
    clock_pin: str = Field(min_length=1)
    segment: str = Field(min_length=1)


class Ddr4Controller(BaseModel):
    """An UltraScale DDR4 memory controller (``xilinx.com:ip:ddr4``) as data:
    ``params`` are its ``CONFIG.*`` properties, applied verbatim. This
    controller has no project file that owns pin placement, so the pins of
    its ``ddr4_*`` and ``ddr4_sys_clk_*`` ports go in the tier's
    ``constraints_xdc``. ``tie_low_ports`` names board pins outside the
    controller's interface that the shell drives low (a DRAM test-enable, an
    address bit the fitted parts do not use)."""

    model_config = ConfigDict(frozen=True)

    params: Mapping[str, str]
    tie_low_ports: tuple[str, ...] = ()

    @field_validator("params")
    @classmethod
    def _freeze_params(cls, value: Mapping[str, str]) -> Mapping[str, str]:
        if not value:
            raise ValueError("a ddr4 controller needs its CONFIG parameters")
        return MappingProxyType(dict(value))

    @field_serializer("params")
    def _serialize_params(self, value: Mapping[str, str]) -> dict[str, str]:
        return dict(value)

    def to_tcl_config(self, *, indent: str = "    ") -> str:
        return " \\\n".join(f"{indent}CONFIG.{key} {{{value}}}" for key, value in self.params.items())

    def reference_clock_hz(self) -> int:
        """The reference clock the controller is configured for, from
        ``C0.DDR4_InputClockPeriod`` (picoseconds)."""
        period_ps = self.params.get("C0.DDR4_InputClockPeriod", "")
        if not period_ps.isdigit() or int(period_ps) == 0:
            raise ValueError(f"cannot read the ddr4 reference clock period from C0.DDR4_InputClockPeriod: {period_ps!r}")
        return round(1e12 / int(period_ps))


class StorageTier(BaseModel):
    """One declared storage tier of a platform's inventory. ``owned`` tiers
    back private single-cycle arenas; ``shared`` tiers sit behind handle-based
    transactions. Far technologies are schema-legal and HDL-absent until their
    tripwire fires (STORAGE_AND_NOC.md). A DDR tier carries its controller one
    of three ways: ``mig_prj_xml`` (the text of a 7-series MIG project, which
    also owns pin placement), ``ddr4`` (an UltraScale DDR4 controller) or
    ``processor_port`` (the DDR of the processor that is the host link's
    bridge). Each way the platform option holds the whole configuration and
    no file sits beside it.
    ``constraints_xdc`` carries the memory system's additions to the board
    pin constraints: IOSTANDARDs for the controller reference clock and
    calibration LEDs beside a MIG project, the full pin placement for a
    ``ddr4`` controller."""

    model_config = ConfigDict(frozen=True)

    name: str = Field(min_length=1)
    technology: StorageTechnology
    capacity_bytes: int = Field(gt=0)
    access: StorageAccess
    persistent: bool = False
    bandwidth_bytes_per_s: int | None = Field(default=None, gt=0)
    mig_prj_xml: str | None = None
    ddr4: Ddr4Controller | None = None
    processor_port: ProcessorPort | None = None
    constraints_xdc: str = ""

    @model_validator(mode="after")
    def _one_controller(self) -> StorageTier:
        carried = [
            name
            for name, present in (
                ("a mig_prj_xml", bool(self.mig_prj_xml)),
                ("a ddr4 controller", self.ddr4 is not None),
                ("a processor_port", self.processor_port is not None),
            )
            if present
        ]
        if len(carried) > 1:
            raise ValueError(f"storage tier {self.name!r} carries {' and '.join(carried)}: a tier has one controller")
        return self

    def mig_reference_clock_hz(self) -> int:
        """The reference clock the MIG project is configured for, from its
        ``InputClkFreq`` (MHz)."""
        match = re.search(r"<InputClkFreq>\s*([0-9.]+)\s*</InputClkFreq>", self.mig_prj_xml or "")
        if match is None:
            raise ValueError(f"storage tier {self.name!r}: cannot read the reference clock from the MIG project's InputClkFreq")
        return round(float(match.group(1)) * 1e6)


class DdrStaging(BaseModel):
    """Where a host stages job data in a board's DDR: the input regions, the
    result region, and the alignment those addresses obey.

    These are BOARD facts, and they were previously host-side Python
    constants with an inline `memory_bytes > 1 << 32` conditional standing
    in for "this is the bigger board". A conditional is not configuration:
    it hides one board's layout inside another's code path, and the next
    board needs a second branch. Declaring them per platform is the same
    rule host_access already follows.

    Addresses are offsets into the tier this staging describes, so a board
    whose DDR is not at zero states its own base rather than relying on one.
    """

    model_config = ConfigDict(frozen=True)

    tier: str = "ddr"
    input_addresses: tuple[int, ...]
    input_bytes: int
    output_address: int
    output_bytes: int
    address_align: int

    @field_validator("input_addresses")
    @classmethod
    def _at_least_one_input(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        if not value:
            raise ValueError("ddr staging needs at least one input region")
        return value

    def aligned(self) -> bool:
        addresses = (*self.input_addresses, self.output_address)
        return all(address % self.address_align == 0 for address in addresses)


class HostAccess(BaseModel):
    """How the bench host reaches the board: the PCI identity/topology the
    hardware plans probe and the programming cable. These are measured
    bench facts (BDFs, bridge rescan order, runtime-PM device patterns) —
    board/host configuration, not code defaults."""

    model_config = ConfigDict(frozen=True)

    pci_id: str
    endpoint_bdf: str
    # explicit, not defaulted: an empty tuple is meaningful (global rescan
    # only / no runtime-PM holds), so each board states its own values
    rescan_bdfs: tuple[str, ...]
    runtime_pm_patterns: tuple[str, ...]
    # the dau-utils console scripts as this host resolves them (a full path
    # when the privileged steps run under a prefix whose PATH differs)
    runtime_pm_executable: str
    deadman_executable: str
    jtag_cable: str
    # the endpoint's direct upstream bridge, for the secondary-bus reset
    # (PERST#-equivalent) that re-inits the PCIe core after a volatile
    # reprogram; a measured bench fact, explicit rather than inferred from
    # rescan_bdfs order
    reset_bridge_bdf: str | None = None
    # remove that bridge before the rescan that follows a volatile reprogram.
    # A rescan leaves an enabled bridge's windows as they are, so a design
    # whose BARs need a window the firmware did not open at boot enumerates
    # with BARs assigned and reads all-ones. A bridge the rescan finds again
    # has its windows programmed. A measured bench fact
    rescan_removes_bridge: bool = False
    # command prefix for the host-side PRIVILEGED PCIe steps (sysfs writes,
    # setpci, the runtime-PM hold), e.g. ("sudo",). The deadman self-escalates
    # (it invokes `sudo systemctl` itself) and the JTAG programmer runs
    # unprivileged, so this wraps ONLY the steps that write sysfs/config space.
    # Empty (the default) = already privileged, or an unprivileged host.
    privilege_prefix: tuple[str, ...] = ()
    # openFPGALoader's SPI-over-JTAG bridge bitstream for this board's part,
    # as installed on this host: the spi-flash plan loads it to reach the
    # configuration flash. A host fact because the path is where this host's
    # openFPGALoader keeps it (the binary's compiled-in path can be wrong).
    spi_bridge_bitstream: str | None = None

    @field_validator("pci_id")
    @classmethod
    def _pci_id_syntax(cls, value: str) -> str:
        if not _PCI_ID.fullmatch(value):
            raise ValueError(f"host access pci_id must be vendor:device hex (e.g. 10ee:7011), got {value!r}")
        return value.lower()

    @field_validator("endpoint_bdf", "reset_bridge_bdf")
    @classmethod
    def _bdf_syntax(cls, value: str | None) -> str | None:
        if value is not None and not _BDF.fullmatch(value):
            raise ValueError(f"host access BDF must be dddd:bb:dd.f (e.g. 0000:04:00.0), got {value!r}")
        return value

    @field_validator("rescan_bdfs")
    @classmethod
    def _bdfs_syntax(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        bad = [bdf for bdf in value if not _BDF.fullmatch(bdf)]
        if bad:
            raise ValueError(f"host access rescan_bdfs must be dddd:bb:dd.f, got {bad}")
        return value

    @field_validator("privilege_prefix")
    @classmethod
    def _argv_tokens(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        # the prefix is spliced into argv ahead of sysfs and setpci commands; a
        # token with shell syntax in it is not a privilege wrapper
        bad = [token for token in value if not _ARGV_TOKEN.fullmatch(token)]
        if bad:
            raise ValueError(f"host access privilege_prefix must be plain argv tokens (an executable and flags), got {bad}")
        return value


class PlatformDefinition(BaseModel):
    """One target board as data.

    ``constraints_xdc`` is the board pin-constraint text (the shell project
    generators prepend their banner); ``lane_placements`` is the GT lane
    swizzle applied as a pre-``opt_design`` implementation hook (empty means
    the board needs none). ``placeholders`` names hardware-derived values
    that have *not* been measured on the board yet (e.g.
    ``host_link.xdma_personality`` before the XCI delta is audited) —
    ``require_measured`` refuses such boards for real builds while config-only
    generation stays open. ``host_access`` carries the bench host's measured
    access facts (PCI identity, endpoint/bridge BDFs, runtime-PM patterns,
    JTAG cable, dau-utils executables) that ``HardwareToolchainConfig.for_platform``
    composes from.

    ``job_clock_mhz`` decouples the job logic's clock from the XDMA's
    ``axi_aclk``: when set, the shell generators derive a job clock at that
    frequency from ``axi_aclk`` (MMCM) and clock-convert both the register
    aperture and the memory path in the smartconnects, so a personality
    that forces a faster ``axi_aclk`` (250 MHz at Gen2 x8) never drags the
    proven job-logic timing closure with it. ``None`` keeps the job logic
    on ``axi_aclk`` unchanged."""

    model_config = ConfigDict(frozen=True)

    name: str
    part: str
    budget: ResourceBudget
    host_link: HostLink
    storage_tiers: tuple[StorageTier, ...] = ()
    # which shared tier a BUILD instantiates (a bitstream drives one memory
    # controller); None = the first shared tier
    active_memory_tier: str | None = None
    host_access: HostAccess | None = None
    # where the host stages job data in this board's DDR; unset means the
    # board has not declared one and a caller must not invent it
    ddr_staging: DdrStaging | None = None
    constraints: tuple[str, ...] = ()
    constraints_xdc: str = ""
    lane_placements: tuple[tuple[int, str], ...] = ()
    # the platform's on-wire identity word (1–4 ASCII bytes) advertised in the
    # PLATFORM_ID register: the shell generators encode it into the identity
    # block so first-power reads back the right platform. REQUIRED: with a
    # default, a board that forgot to state one would carry another board's
    # identity into its shell.
    platform_id: str
    # how this board is programmed when no `programmer=` group is composed
    # (a Programmer model, e.g. OpenFpgaLoaderProgrammer for a JTAG board)
    programmer: Programmer
    # the flash device's boot bus width when the board self-configures from
    # SPI (e.g. 4 for an SPIx4 part): a raw-bit JTAG `-f` write to such a
    # flash leaves the board memory-dead — persistent programming must go
    # through the vivado cfgmem path. None = no SPI-boot constraint. Only 4
    # is supported: the cfgmem generator (flash.tcl / vivado_build_tcl)
    # writes SPIx4; another width would need its own cfgmem-generation path.
    spi_boot_buswidth: Literal[4] | None = None
    # the SPI configuration clock rate (MHz) baked into the bitstream for a
    # self-configuring board. It sets how long the board takes to come up
    # from flash, so it is a measured board fact rather than a tool default.
    spi_boot_configrate: int | None = None
    # the platform's supported memory-read width tiers (the precompiled
    # bitstream catalog dimension): each entry is a legal `width=` build
    # selection on this board. Bounded by the memory system's AXI width and
    # by what has closed timing on the part — a build request outside the
    # list is refused before any tool runs.
    width_tiers: tuple[WidthTier, ...]
    # job_clock_mhz is a CONVERSION REQUEST, not a frequency fact: its
    # presence makes the shell insert a clock converter and run the job logic
    # at this rate; its absence means the job inherits the XDMA axi_aclk
    # unconverted (a Gen2 x4 board leaving it None still runs at 125 MHz).
    # Anything that needs the actual frequency (pricing against measured
    # resource points, rate models) must ask effective_job_clock_mhz().
    job_clock_mhz: int | None = None
    # the job clocks a shell build of this board may run at, fastest first.
    # A build takes the fastest one at which each of its design's cores
    # holds a measurement that met timing, and steps down to the next when
    # no implementation strategy closes. Empty builds at
    # effective_job_clock_mhz() and nowhere else. A job_clock_mhz outside a
    # non-empty list is refused: a build would never run at it.
    job_clock_tiers_mhz: tuple[int, ...] = ()
    # the implementation strategies a shell build of this board tries, in
    # order, until one closes timing (Vivado strategy names). A board whose
    # worst path sits in fixed vendor logic closes with one placement and
    # misses with the next for the same design, so which strategy to use is
    # found by trying, and the order is the board's. Empty keeps the tool's
    # default and builds once.
    impl_strategies: tuple[str, ...] = ()
    # the board's measured design-point tuning; None prices every design
    # untuned and says so (see PlatformCalibration)
    calibration: PlatformCalibration | None = None
    placeholders: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _storage_tiers_cohere(self) -> PlatformDefinition:
        names = [tier.name for tier in self.storage_tiers]
        if len(names) != len(set(names)):
            raise ValueError(f"duplicate storage tier names: {names}")
        if self.active_memory_tier is not None:
            tier = next((t for t in self.storage_tiers if t.name == self.active_memory_tier), None)
            if tier is None:
                raise ValueError(f"active_memory_tier {self.active_memory_tier!r} names no declared tier")
            if tier.access != "shared":
                raise ValueError(f"active_memory_tier {self.active_memory_tier!r} is owned, not shared")
        return self

    @model_validator(mode="after")
    def _job_clock_is_a_tier(self) -> PlatformDefinition:
        if self.job_clock_tiers_mhz and self.job_clock_mhz not in self.job_clock_tiers_mhz:
            raise ValueError(f"job_clock_mhz {self.job_clock_mhz} is not one of job_clock_tiers_mhz {list(self.job_clock_tiers_mhz)}")
        return self

    @property
    def memory(self) -> StorageTier:
        """The memory system this build instantiates: the named active shared
        tier, else the first shared tier. A property, not a field — the
        inventory is ``storage_tiers``; this is a selection over it."""
        if self.active_memory_tier is not None:
            return next(t for t in self.storage_tiers if t.name == self.active_memory_tier)
        shared = next((t for t in self.storage_tiers if t.access == "shared"), None)
        if shared is None:
            raise ValueError(f"platform {self.name!r} declares no shared storage tier")
        return shared

    def effective_job_clock_mhz(self) -> int:
        """The frequency the job logic actually runs at: ``job_clock_mhz``
        when a converter is requested, otherwise the XDMA ``axi_aclk`` the
        job inherits (125 for a Gen2 x4 personality). This is the clock
        to price and rate-model against; ``job_clock_mhz`` alone cannot
        answer that question because ``None`` there means "unconverted", not
        "unknown"."""
        return self.job_clock_mhz or self.host_link.axi_clock_mhz()

    @field_validator("name", "part")
    @classmethod
    def _nonempty(cls, value: str, info) -> str:
        if not value:
            raise ValueError(f"platform {info.field_name} must be non-empty")
        return value

    @field_validator("width_tiers")
    @classmethod
    def _valid_width_tiers(cls, value: tuple[WidthTier, ...]) -> tuple[WidthTier, ...]:
        if not value:
            raise ValueError("width_tiers must name at least one tier")
        if len(set(value)) != len(value):
            raise ValueError(f"width_tiers has duplicates: {value}")
        return value

    @field_validator("platform_id")
    @classmethod
    def _valid_platform_id(cls, value: str) -> str:
        # 1–4 ASCII bytes: it must fit a single 32-bit PLATFORM_ID word (the
        # same rule dau-core's encoder enforces; checked here without importing
        # the private core, per this module's public/private wall)
        try:
            encoded = value.encode("ascii")
        except UnicodeEncodeError as exc:
            raise ValueError(f"platform_id must be ASCII, got {value!r}") from exc
        if not 1 <= len(encoded) <= 4:
            raise ValueError(f"platform_id must be 1 to 4 ASCII bytes, got {value!r}")
        return value

    @field_validator("job_clock_mhz")
    @classmethod
    def _valid_job_clock(cls, value: int | None) -> int | None:
        if value is not None and value <= 0:
            raise ValueError("job_clock_mhz must be positive when set")
        return value

    @field_validator("job_clock_tiers_mhz")
    @classmethod
    def _valid_job_clock_tiers(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        if any(clock <= 0 for clock in value) or list(value) != sorted(set(value), reverse=True):
            raise ValueError(f"job_clock_tiers_mhz must be positive and strictly descending, got {value!r}")
        return value


class ResourceUse(Protocol):
    """Anything carrying a placed-resource count — dau-core's
    ``ResourceEnvelope`` (and ``estimated_resources(spec)``) satisfies it.
    Read-only, so a frozen model qualifies."""

    @property
    def lut(self) -> int: ...

    @property
    def ff(self) -> int: ...

    @property
    def bram36(self) -> float: ...

    @property
    def dsp(self) -> int: ...


class FitReport(BaseModel):
    """Whether a design's resources fit a platform, with per-resource
    detail. ``headroom`` is ``budget - used`` (negative where over);
    ``utilization`` is ``used / budget``."""

    fits: bool
    headroom: dict[str, float]
    utilization: dict[str, float]


class PlaceholderPlatformError(ValueError):
    """Raised when a platform whose hardware-derived values are still
    placeholders is used for a real build."""


def require_measured(platform: PlatformDefinition) -> None:
    """Refuse a placeholder board for hardware-affecting work: raises
    ``PlaceholderPlatformError`` naming the unmeasured values. Config-only
    generation does not call this — a placeholder board may generate a
    project, never build or program one."""
    if platform.placeholders:
        raise PlaceholderPlatformError(
            f"platform {platform.name!r} carries placeholder values ({', '.join(platform.placeholders)}); "
            "measure them on hardware and clear `placeholders` before building"
        )


def fits(used: ResourceUse, platform: PlatformDefinition) -> FitReport:
    """Check placed/estimated resources against a platform's budget."""
    budget = platform.budget
    budget_by = {"lut": budget.lut, "ff": budget.ff, "bram36": budget.bram36, "dsp": budget.dsp}
    used_by = {"lut": used.lut, "ff": used.ff, "bram36": used.bram36, "dsp": used.dsp}
    headroom = {key: budget_by[key] - used_by[key] for key in budget_by}
    utilization = {key: used_by[key] / budget_by[key] for key in budget_by}
    return FitReport(fits=all(value >= 0 for value in headroom.values()), headroom=headroom, utilization=utilization)


def min_lanes_for_full_rate(data_width: WidthTier) -> int:
    """The width-tier sizing law: a W-bit front delivers W/128 quad rows per
    beat and each lane drains one row per two cycles, so a catalog image
    sized to the front's delivered bandwidth needs ``lanes >= 2 * (W/128)``
    (64-bit two-beat framing is half a row per cycle — one lane matches it).
    Today's wide dispatcher serializes to one row per cycle, which two lanes
    already saturate; the law sizes for the front's full rate so precompiled
    images do not under-lane when parallel dispatch lands."""
    if data_width not in WIDTH_TIERS:
        raise ValueError(f"data_width must be one of {WIDTH_TIERS}, got {data_width}")
    return max(1, 2 * (data_width // 128))


def max_lanes(lane_resources: ResourceUse, platform: PlatformDefinition, *, overhead: ResourceUse | None = None) -> int:
    """The envelope's lane ceiling: how many copies of one lane's resource
    footprint fit the platform budget after the composition's shared
    overhead (front/dispatcher/reader — pass the non-lane remainder as
    ``overhead``). Returns 0 when even the overhead alone does not fit —
    the caller decides whether that is a refusal or a smaller design.
    (Lane count is also a timing-closure knob — the 2026-07-19 lesson —
    so the pricing layer treats this as a CEILING, not a target.)"""
    budget = platform.budget

    def _halves(value: float, label: str) -> int:
        # BRAM counts in exact half-BRAM36 (RAMB18) units: float floor
        # division undercounts (335 // 0.1 == 3349.0) and real placements
        # are half-granular anyway
        halves = round(value * 2)
        if abs(value * 2 - halves) > 1e-9:
            raise ValueError(f"{label} bram36 must be half-BRAM granular, got {value}")
        return halves

    for label, use in (("lane_resources", lane_resources), ("overhead", overhead)):
        if use is not None and (use.lut < 0 or use.ff < 0 or use.bram36 < 0 or use.dsp < 0):
            raise ValueError(f"{label} components must be nonnegative")
    remaining = {
        "lut": budget.lut - (overhead.lut if overhead is not None else 0),
        "ff": budget.ff - (overhead.ff if overhead is not None else 0),
        "bram36": _halves(budget.bram36, "budget") - (_halves(overhead.bram36, "overhead") if overhead is not None else 0),
        "dsp": budget.dsp - (overhead.dsp if overhead is not None else 0),
    }
    if any(value < 0 for value in remaining.values()):
        return 0
    per_lane = {
        "lut": lane_resources.lut,
        "ff": lane_resources.ff,
        "bram36": _halves(lane_resources.bram36, "lane_resources"),
        "dsp": lane_resources.dsp,
    }
    ceilings = [remaining[key] // per_lane[key] for key in per_lane if per_lane[key] > 0]
    if not ceilings:
        raise ValueError("lane_resources must use at least one resource")
    return int(min(ceilings))
