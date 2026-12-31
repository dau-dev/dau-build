"""Generic scan-composition shell-top generator.

A scan composition is the one-scan-N-lanes shape: an AXI burst reader scans
the input window once and fans the row stream to N lanes — each an optional
partition filter feeding an ordered chain of operator stages into a
terminal operator core and a record writer with its own output-address
register — behind an AXI-Lite register aperture. The walker
consumes plain data (module names, config-port bindings, register offsets)
and emits the plain-Verilog top (Vivado block-design module references
reject SystemVerilog tops), so it carries no registry and no private
imports: callers describe their composition as a ``ScanComposition`` and
optionally hand over the cores' HDL sources for slang-backed interface
validation (``dau_build.sv_contract``) before emission.

A composition may also declare a ``handle_table_capacity``, which replaces
the job's raw input address with a generation-checked handle. That is a
SAFETY layer, not a capability: a resident dataset already runs on raw
addresses, and the table changes nothing about how fast it runs. What it
changes is what happens after a free — a raw address still reads, it just
reads whoever holds that space now, while a handle whose generation has
moved on is refused with a defined error. The default is no table, and a
composition without one emits byte-identically to before the table existed.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import NamedTuple

from ccflow import BaseModel
from pydantic import ConfigDict, Field, field_serializer, field_validator

from dau_build.platforms import WIDTH_TIERS, WidthTier

__all__ = (
    "HANDLE_CONTROL_FREE_BIT",
    "HANDLE_CONTROL_INSTALL_BIT",
    "HANDLE_FAULT_BAD_ID",
    "HANDLE_FAULT_OUT_OF_BOUNDS",
    "HANDLE_FAULT_STALE",
    "MAX_HANDLE_TABLE_CAPACITY",
    "CoreInstance",
    "Lane",
    "RegisterLayout",
    "ScanComposition",
    "ScanCompositionError",
    "generate_scan_composition_sim_sv",
    "generate_scan_composition_top_sv",
    "generate_shell_handle_table_v",
    "handle_table_index_width",
)

# Shell-level job error codes for a refused handle. They sit at the top of the
# 8-bit space beside the shell's own 0xFE (input length off the row grid) so a
# core's codes -- allocated from the bottom -- can never collide with them.
HANDLE_FAULT_BAD_ID = 0xFD  # the id names no slot of this table
HANDLE_FAULT_STALE = 0xFC  # the slot is freed, or holds a different generation
HANDLE_FAULT_OUT_OF_BOUNDS = 0xFB  # the job asks for more bytes than the grant

# Which bit of the HANDLE_CONTROL write commits the staged entry, and which
# frees the slot. Named because the host writes these from the other side of
# the aperture, and a bit position that lives only inside a Verilog string
# literal is a number two codebases have to agree on by memory.
HANDLE_CONTROL_INSTALL_BIT = 0
HANDLE_CONTROL_FREE_BIT = 1

# The table is flops (see generate_shell_handle_table_v); past a few hundred
# entries that stops being the right shape, and a capacity that large is far
# more likely a units mistake than an intent.
MAX_HANDLE_TABLE_CAPACITY = 256


class ScanCompositionError(ValueError):
    """The composition is not emittable (shape or interface violation)."""


class CoreInstance(BaseModel):
    """One HDL module plus its config-port bindings (SystemVerilog literals
    or expressions in terms of the top's signals) and any module-parameter
    overrides (``params``: SystemVerilog PARAMETERs — elaboration-time sizes
    like the membership core's ``KEY_SPACE`` — emitted as a ``#(...)`` override
    on the instance). A core with no ``params`` is emitted exactly as before
    the channel existed (no ``#(...)``), so every param-less golden stays
    byte-identical."""

    model_config = ConfigDict(frozen=True)

    module: str
    # read-only once built: the walker emits HDL from these maps, so a
    # caller mutating one after validation would change the generated top
    config: Mapping[str, str] = Field(default_factory=lambda: MappingProxyType({}))
    params: Mapping[str, int] = Field(default_factory=lambda: MappingProxyType({}))
    # a CHAIN STAGE that emits a success close-out per batch (a terminal-shaped
    # core fused mid-lane: the as-of join, the grouped aggregator). The lane
    # status mux allows exactly one close-out, so such a stage's status is
    # DRAINED (accepted immediately) and only its ERRORS are latched into the
    # lane status — the fused-chain protocol. False for the silent-on-success
    # stages (filters, maps, key rewrites), which keep the byte-identical
    # upstream-first mux. The private bridge sets this from the registry; this
    # public generator cannot consult it.
    closes_out: bool = False
    # a core that selects one lane's rows from the broadcast (a row-atomic
    # filter, silent on success). Placed first in a lane, it is the lane's
    # partition filter. The private bridge sets this from the registry; this
    # public generator cannot consult it.
    lane_partition: bool = False
    # THE CONFIG PORTS A HOST WRITES AT RUN TIME, each by the window offset
    # of its register (the low word; a port wider than 32 bits takes the
    # words after it). The port's ``config`` value, a sized literal, is what
    # the register resets to, so a design nobody writes to behaves as its
    # literals say. A port left out stays bound to its literal. The private
    # bridge assigns the offsets; this public generator only places them.
    config_registers: Mapping[str, int] = Field(default_factory=lambda: MappingProxyType({}))

    @field_validator("config", "params", "config_registers")
    @classmethod
    def _read_only(cls, value: Mapping) -> Mapping:
        return MappingProxyType(dict(value))

    @field_serializer("config", "params", "config_registers")
    def _serialize_map(self, value: Mapping) -> dict:
        return dict(value)


class Lane(BaseModel):
    """One lane of the scan: its cores in stream order, and the name of the
    last core's trailing status-counter port. The last core is the ``sink``;
    a first core marked ``lane_partition`` is the lane's row-atomic
    ``partition`` filter; the cores between them are the ``chain`` of
    mid-lane operator stages (filter -> map -> ...). Chain stages speak the
    same stream+status contract but need no count port; their statuses feed
    the lane's status mux upstream-first, so a mid-chain close-out (zero
    rows, torn row, bad config) wins over the sink's.

    Status contract (composer's obligation — the walker is generic and
    cannot check module semantics): exactly one success close-out per lane
    per batch. Chain stages and partition filters must be SILENT on
    success (status only when the downstream cannot see the batch end);
    only the sink closes out every batch — the record writer consumes
    exactly one producer status. A close-out-on-success stage mid-chain
    would leave a second status pending after the writer is done;
    registry-aware composers (dau-core ScanCompositionSpec) reject that
    shape up front. On an error close-out the shell's pipeline_error_reset
    resets the lane, clearing any mid-stream stage.

    A lane may END IN A SPLIT instead of a sink: with ``branches`` its cores
    are the trunk (an optional partition filter, then chain stages, possibly
    none), and a stream broadcast hands every word leaving the trunk to
    every branch, each a lane of its own shape. Each sink gets its own record
    writer and lane register block, numbered lane by lane and depth-first
    within a lane. A trunk's statuses are drained and latched like a fused
    stage's: its errors, and its close when it ends a batch having passed
    nothing on, reach every sink below it. Only a sink names a
    ``count_port``."""

    model_config = ConfigDict(frozen=True)

    cores: tuple[CoreInstance, ...]
    count_port: str | None = None
    branches: tuple[Lane, ...] = ()

    @property
    def sink(self) -> CoreInstance:
        if self.branches:
            raise ScanCompositionError("a branched lane has one sink per branch")
        return self.cores[-1]

    @property
    def partition(self) -> CoreInstance | None:
        if not self.cores or not self.cores[0].lane_partition:
            return None
        return self.cores[0] if len(self.cores) > 1 or self.branches else None

    @property
    def chain(self) -> tuple[CoreInstance, ...]:
        stages = self.cores[1:] if self.partition is not None else self.cores
        return stages if self.branches else stages[:-1]


class _Split(NamedTuple):
    """One branched segment of a lane, as the walker places it: its trunk
    then a broadcast to its branches. ``feed`` is the (split, port) feeding
    it, None at a lane's root; ``ancestors`` are the splits from the lane's
    root down to and including this one."""

    lane: int
    segment: Lane
    feed: tuple[int, int] | None
    ancestors: tuple[int, ...]


class _Window(NamedTuple):
    """One sink and the lane register block its record writer backs."""

    lane: int
    segment: Lane
    feed: tuple[int, int] | None
    ancestors: tuple[int, ...]


def _tree(composition: ScanComposition) -> tuple[tuple[_Split, ...], tuple[_Window, ...]]:
    """Every split and every window of the composition: lane by lane, and
    depth-first within a lane. A lane that does not branch is one window and
    no split."""
    splits: list[_Split] = []
    windows: list[_Window] = []

    def visit(lane: int, segment: Lane, feed: tuple[int, int] | None, ancestors: tuple[int, ...]) -> None:
        if not segment.branches:
            windows.append(_Window(lane, segment, feed, ancestors))
            return
        node = len(splits)
        splits.append(_Split(lane, segment, feed, (*ancestors, node)))
        for port, branch in enumerate(segment.branches):
            visit(lane, branch, (node, port), (*ancestors, node))

    for index, lane in enumerate(composition.lanes):
        visit(index, lane, None, ())
    return tuple(splits), tuple(windows)


def _windows(composition: ScanComposition) -> tuple[_Window, ...]:
    return _tree(composition)[1]


def _tree_cores(lane: Lane) -> tuple[CoreInstance, ...]:
    return (*lane.cores, *(core for branch in lane.branches for core in _tree_cores(branch)))


class RegisterLayout(BaseModel):
    """Window-relative register offsets the generated top decodes (only
    addr[11:0] selects a register: the window sits at a 4 KiB-aligned BAR
    offset). Defaults match the DAU stream-job register contract and its
    broadcast-NoC lane register block: one ``lane_stride``-sized window per
    lane starting at ``lane_base``, lane registers relative to the lane
    window."""

    model_config = ConfigDict(frozen=True)

    last_error: int = 0x02C
    job_control: int = 0x050
    load_phase: int = 0x084
    # one bit per lane, emitted only by a composition that declares
    # ``lane_enable``; it sits in the free words after LOAD_PHASE
    lane_enable: int = 0x088
    job_status: int = 0x054
    input_address_low: int = 0x058
    input_address_high: int = 0x05C
    input_length_low: int = 0x060
    # the handle-table aperture, emitted only by a composition that declares a
    # capacity. It sits above the contract's capability block (which ends at
    # 0x0D0) and below the lane block at 0x100, so adding it moves no existing
    # offset. Deliberately NOT the 0x090-0x0A0 gap: a static composed-pipeline
    # shell already decodes its filter/map configuration there, and while no
    # bitstream is ever both personalities, one aperture per address is a
    # property worth having rather than an invariant to remember.
    handle_index: int = 0x0D4
    handle_base_low: int = 0x0D8
    handle_base_high: int = 0x0DC
    handle_length: int = 0x0E0
    handle_generation: int = 0x0E4
    handle_control: int = 0x0E8
    job_handle_id: int = 0x0EC
    job_handle_generation: int = 0x0F0
    lane_base: int = 0x100
    lane_stride: int = 0x20
    lane_output_address_low: int = 0x00
    lane_output_address_high: int = 0x14
    lane_result_length_low: int = 0x04
    lane_record_count_low: int = 0x08
    lane_record_count_high: int = 0x0C
    lane_error: int = 0x10

    def lane_register(self, lane: int, offset: int) -> int:
        """Window offset of one lane's register."""
        return self.lane_base + lane * self.lane_stride + offset


class ScanComposition(BaseModel):
    """One scan fanned to ``len(lanes)`` lanes with per-lane output regions
    and the lane register block.

    Two fan-out shapes: the default broadcasts the scan to every lane (each
    lane's optional ``partition`` filter selects its rows), or a shared
    ``partitioner`` routes each row to exactly one lane — lanes then carry
    no per-lane partition.

    One optional front-stage core may be placed between the burst reader and
    the fan-out. ``front_unpack`` widens packed fields; ``front_gearbox``
    turns wide reader beats into whole ``input_row_bytes`` records for a
    shared dispatcher. Absent (``None``), the top emits exactly as before —
    every param-less golden stays byte-identical.

    ``wide_lane`` selects the registry-legalized shape whose stages consume
    the burst reader's whole wide beat: one lane takes the stream directly,
    several take it through the stream broadcast at the beat width. The
    private bridge sets this flag; this public generator cannot consult its
    registry."""

    model_config = ConfigDict(frozen=True)

    name: str
    module_name: str
    lanes: tuple[Lane, ...]
    partitioner: CoreInstance | None = None
    front_unpack: CoreInstance | None = None
    front_gearbox: CoreInstance | None = None
    burst_beats: int = 32
    addr_width: int = 32
    # the memory read datapath width (the width-tier catalog knob): the burst
    # reader's DATA_WIDTH and, for a dispatch-shaped scan, the row-stream
    # framing into the fan-out. 64 (default) keeps the classic single shared
    # M_AXI byte-identical; 128/256/512 split a wide read-only M_AXI_R off from
    # the narrow write M_AXI_W (the record writers stay 64-bit) so a wide DDR
    # read never forces narrow writes on a wide bus.
    data_width: WidthTier = 64
    wide_lane: bool = False
    # the byte size of ONE record the composition's first consumer reads.
    # 16 is the standard quad row; a fused chain whose head takes a wider
    # record (the as-of join's 24-byte 3-word record) must say so or the
    # length gate rejects an odd number of perfectly good records. The
    # register can only enforce power-of-two alignment, so the gate uses
    # the largest power of two dividing this — a length that is on the
    # word grid but tears a record is the head core's ERR_STREAM job (the
    # same division of labour the packed front already uses).
    input_row_bytes: int = 16
    # capability words the identity block advertises (register map 0.2).
    # These are caller-computed data — the walker never guesses them: the
    # bitmaps default to zero ("advertise nothing") so a composition only
    # advertises what its composer declared, and the lane-count word is
    # always the composed lane count.
    operator_bitmap: int = 0x0000_0000
    host_opcode_bitmap: int = 0x0000_0000
    sort_capacity: int = 0
    # A 64-bit identity for THIS composition, advertised so a host can ask
    # "is the device running the design I think it is". The advertised
    # capability words cannot answer that: distinct designs routinely share
    # them (q19-scan and q19-packed-wide advertise identically). Caller
    # computed like the bitmaps -- the walker never guesses it -- and zero
    # means "not stamped", which is what an unstamped shell reads back as.
    build_id: int = 0
    # THE HANDLE TABLE, opt-in. Zero (the default) keeps the job's input
    # address the raw register a host writes -- the shape residency runs on
    # today, emitted byte-identically. A positive capacity replaces that raw
    # address with a generation-checked identity: the host allocator programs
    # this many slots over the register aperture, a job names one, and the
    # shell resolves it or refuses the job. The value is the number of
    # concurrently live allocations the personality must hold, and it is a
    # PLANNED number (design principle 1: capacity is refused, not discovered)
    # -- a job naming a slot the table does not have is a fault, not a resize.
    handle_table_capacity: int = 0
    # THE LANE ENABLE, opt-in. With it the top carries a register holding one
    # bit per lane, reset to every lane on. A lane whose bit is clear takes
    # no rows from the broadcast, starts no writer, counts as done and has
    # its error masked, so one design can hold lanes for several queries and
    # a job runs only the lanes its query uses. A host writes it between
    # jobs, like the job's other registers.
    lane_enable: bool = False
    registers: RegisterLayout = RegisterLayout()

    def model_post_init(self, _context) -> None:
        _validate_composition_shape(self)


def _largest_power_of_two_divisor_bits(row_bytes: int) -> int:
    """The alignment the length gate can enforce for a record of
    ``row_bytes``: the exponent of the largest power of two dividing it
    (16 -> 4, 24 -> 3, 8 -> 3). A 24-byte record is not power-of-two
    sized, so the gate admits every 8-byte-aligned length and leaves a
    torn record to the head core's ERR_STREAM path."""
    if row_bytes <= 0 or row_bytes % 8:
        raise ScanCompositionError(f"input_row_bytes must be a positive multiple of 8, got {row_bytes}")
    return (row_bytes & -row_bytes).bit_length() - 1


def _length_align_bits(composition: ScanComposition) -> int:
    """The byte grid the job-length gate enforces, for BOTH generators.

    The input length must be a whole number of rows AND of reader beats: at
    a wide bus (data_width > 64) a beat spans several rows, so beat
    alignment (log2(data_width/8)) dominates the row grid. Packed rows land
    one per 8-byte word (unpack mode) and pre-widened quad rows are two
    8-byte words, so a front-unpack composition sits on an 8-byte row grid;
    otherwise the row grid is the largest power of two dividing the declared
    record size, and a length on that grid that still tears a record is the
    head core's ERR_STREAM job.

    ONE derivation, read by the shell top and by the sim harness. They used
    to compute it separately, and the sim's copy -- ``3 if front_unpack else
    4`` -- read neither ``input_row_bytes`` nor ``data_width``. So at every
    declared record size but 16 the bench parameterized the reader's
    ``LENGTH_ALIGN_BITS`` differently from the shell it is the proof OF: at
    32-byte records the sim accepted a torn-record length the top rejects,
    and at the geared 24-byte record it rejected whole-record jobs the top
    takes. A pre-silicon proof that gates on a different number than the
    board is not a proof of the board.
    """
    row_align = 3 if composition.front_unpack is not None else _largest_power_of_two_divisor_bits(composition.input_row_bytes)
    beat_align = (composition.data_width // 8).bit_length() - 1
    return max(row_align, beat_align)


def _validate_composition_shape(composition: ScanComposition) -> None:
    """The composition's shape and width-coherence invariants. Called from
    ``model_post_init`` AND from both public generators: ``model_copy`` skips
    pydantic validation, so an emitted top/sim must re-check — an incoherent
    copy would otherwise emit Verilog whose feed wires and fan-out port
    widths disagree."""
    if not composition.lanes:
        raise ScanCompositionError("a scan composition needs at least one lane")
    if any(not lane.cores and not lane.branches for lane in composition.lanes):
        raise ScanCompositionError("a lane needs at least one core")
    if any(lane.branches for lane in composition.lanes):
        _validate_branched_lanes(composition)
    if not 0 <= composition.handle_table_capacity <= MAX_HANDLE_TABLE_CAPACITY:
        raise ScanCompositionError(
            f"handle_table_capacity must be between 0 (no table) and {MAX_HANDLE_TABLE_CAPACITY}, got {composition.handle_table_capacity}"
        )
    if composition.wide_lane:
        if composition.partitioner is not None:
            raise ScanCompositionError("a wide_lane scan composition cannot carry a shared partitioner")
        # a PACKED wide lane is the point of the wide unpacker: the front
        # widens SLOTS packed 64-bit rows into the SLOTS quad rows the lane
        # consumes, so the lane sees the front's OUT_WIDTH while the reader
        # moves half the bytes. The width coherence is checked below.
        if composition.front_gearbox is not None:
            raise ScanCompositionError("a wide_lane scan composition cannot carry a front_gearbox")
        if any(lane.partition is not None for lane in composition.lanes):
            raise ScanCompositionError("a wide_lane scan composition cannot carry a lane partition")
    if composition.partitioner is not None:
        for lane in composition.lanes:
            if lane.partition is not None:
                holder = f"branched lane {lane.partition.module!r}" if lane.branches else f"lane sink {lane.sink.module!r}"
                raise ScanCompositionError(f"{holder} carries a partition filter but the scan already has a shared partitioner")
    # Two width surfaces: DATA_WIDTH (the burst reader's DDR read/stream
    # width, the memory-bandwidth knob) and the FEED width entering the
    # fan-out (the rows/cycle framing the dispatcher accepts). A front unpacker
    # widens packed rows; a front gearbox emits one input record; without either
    # front stage the feed IS the reader stream.
    # both the gearbox and the record dispatcher elaboration-guard RECORD_WORDS
    _MAX_RECORD_WORDS = 16
    data_width = composition.data_width
    if data_width not in WIDTH_TIERS:
        raise ScanCompositionError(f"data_width must be one of {WIDTH_TIERS}, got {data_width}")
    if composition.wide_lane and data_width not in (128, 256, 512):
        raise ScanCompositionError(f"wide_lane data_width must be one of (128, 256, 512), got {data_width}")
    if composition.front_unpack is not None and composition.front_gearbox is not None:
        raise ScanCompositionError("front_unpack and front_gearbox are mutually exclusive front-stage slots")
    if composition.front_gearbox is not None:
        if data_width <= 64:
            raise ScanCompositionError("front_gearbox requires data_width > 64")
        if composition.partitioner is None:
            raise ScanCompositionError("front_gearbox requires a shared partitioner")
        if "RECORD_WORDS" in composition.front_gearbox.params:
            raise ScanCompositionError("front_gearbox RECORD_WORDS is derived from input_row_bytes; do not override it via params")
        if "IN_WIDTH" in composition.front_gearbox.params:
            raise ScanCompositionError("front_gearbox IN_WIDTH is derived from data_width; do not override it via params")
        if "cfg_input_records" in composition.front_gearbox.config:
            raise ScanCompositionError("front_gearbox cfg_input_records is derived from input_length_bytes; do not bind it via config")
        _largest_power_of_two_divisor_bits(composition.input_row_bytes)
        # the router's record framing is DERIVED too. Its IN_WIDTH in
        # whole-record mode is the record bus (RECORD_WORDS * 64), so making
        # the caller hand-set it just reintroduces a mismatch the gearbox's
        # own derivation was designed to make unrepresentable.
        for derived in ("IN_WIDTH", "RECORD_WORDS", "RECORD_INPUT"):
            if derived in composition.partitioner.params:
                raise ScanCompositionError(f"partitioner {derived} is derived from the front gearbox's record size; do not override it via params")

    front_width = composition.front_unpack.params.get("OUT_WIDTH", 64) if composition.front_unpack is not None else 64
    if composition.front_gearbox is not None:
        # derived, so the feed-framing rule below sees the record bus
        fanout_width = (composition.input_row_bytes // 8) * 64
    else:
        fanout_width = composition.partitioner.params.get("IN_WIDTH", 64) if composition.partitioner is not None else 64
    if composition.front_unpack is not None:
        if front_width not in (64, 128, 256, 512, 1024):
            raise ScanCompositionError(f"front_unpack OUT_WIDTH must be 64/128/256/512/1024, got {front_width}")
        if composition.wide_lane:
            # PACKED WIDE FEED: two different widths, and conflating them is
            # the hazard. data_width is the READ — SLOTS packed 64-bit rows
            # per beat — while the lane downstream sees SLOTS whole 128-bit
            # quad rows, which is the front's OUT_WIDTH.
            if front_width < 128:
                raise ScanCompositionError(f"a wide lane consumes whole quad rows; front_unpack OUT_WIDTH={front_width} emits at most one")
            slots = front_width // 128
            if data_width != slots * 64:
                raise ScanCompositionError(
                    f"a packed wide feed reads SLOTS packed 64-bit rows per beat; at SLOTS={slots} that is {slots * 64} bits, "
                    f"not data_width={data_width} (set data_width = SLOTS x 64)"
                )
        elif data_width != 64:
            raise ScanCompositionError(
                f"a packed front unpacker reads 64-bit packed rows; data_width={data_width} (wide packed reads) is a follow-up — "
                "drop the front_unpack to feed quad rows at data_width, or keep data_width=64"
            )
        feed_width = front_width
    elif composition.front_gearbox is not None:
        feed_width = composition.input_row_bytes * 8
    else:
        feed_width = data_width
    # behind a gearbox the router's bus carries one whole RECORD, not a row,
    # so its width is a record size (a 3-word record is 192 bits) and the
    # 64/128/256/512 row ladder does not apply. The record still has to be a
    # size the RTL can elaborate: both the gearbox and the dispatcher guard
    # RECORD_WORDS to [1, 16], and a $fatal is a far worse failure than a
    # composition error — it surfaces mid-synthesis with no attribution.
    if composition.front_gearbox is None:
        if fanout_width not in WIDTH_TIERS:
            raise ScanCompositionError(f"the shared partitioner's IN_WIDTH must be one of {WIDTH_TIERS}, got {fanout_width}")
    elif not (64 <= fanout_width <= _MAX_RECORD_WORDS * 64) or fanout_width % 64:
        raise ScanCompositionError(
            f"a geared record bus must be a whole number of 64-bit words, at most {_MAX_RECORD_WORDS}; got {fanout_width} bits "
            f"({composition.input_row_bytes}-byte records)"
        )
    if feed_width > 64 and not composition.wide_lane:
        if composition.partitioner is None:
            raise ScanCompositionError(
                f"a {feed_width}-bit feed stream needs a shared partitioner/dispatcher accepting IN_WIDTH={feed_width}; "
                "the stream broadcast is 64-bit only (each lane would otherwise see every row and every operator would widen)"
            )
        if fanout_width != feed_width:
            raise ScanCompositionError(
                f"the feed stream is {feed_width}-bit but the shared partitioner {composition.partitioner.module!r} accepts "
                f"IN_WIDTH={fanout_width}; the feed and fan-out widths must agree"
            )
    elif fanout_width != 64:
        # a width other than 64 comes from a partitioner's IN_WIDTH or a front
        # gearbox, and a gearbox requires a partitioner, so one is present
        partitioner = composition.partitioner.module if composition.partitioner is not None else "(none)"
        raise ScanCompositionError(
            f"the shared partitioner {partitioner!r} declares IN_WIDTH={fanout_width} but the feed stream is 64-bit; "
            "widen data_width (quad rows) or compose a front_unpack with OUT_WIDTH=128 to drive a wide fan-out"
        )

    _validate_config_registers(composition)
    if composition.lane_enable and len(composition.lanes) > 32:
        raise ScanCompositionError(f"the lane enable is one 32-bit register; {len(composition.lanes)} lanes do not fit it")
    if composition.lane_enable and composition.partitioner is not None:
        raise ScanCompositionError(
            "a shared partitioner routes each row to one lane, so a disabled lane would drop its rows; lane_enable needs the broadcast"
        )

    # two-phase load shape (the walker mirror of the registry-aware dau-core
    # rules — structural only, the walker carries no registry): the reserved
    # load_phase binding is legal ONLY on cfg_load at one chain stage of a
    # lane, uniformly across lanes, with nothing between the reader and the
    # load cores that would transform the LOAD image. The chain stages ahead
    # of a load core are bypassed while the phase is set (_chain_sv). A front
    # unpacker is such a transform unless it binds cfg_bypass to the same
    # symbol, and a loadless lane is harmless when the lanes have enables: a
    # LOAD job enables only the lane it loads
    def _binds_load(core: CoreInstance | None) -> bool:
        return core is not None and core.config.get("cfg_load") == "load_phase"

    def _bypasses_load(core: CoreInstance | None) -> bool:
        return core is not None and core.config.get("cfg_bypass") == "load_phase"

    def _stray(core: CoreInstance | None, allowed: bool) -> None:
        if core is None:
            return
        for key, value in core.config.items():
            if value == "load_phase" and (key != "cfg_load" or not allowed):
                raise ScanCompositionError(
                    f"core {core.module!r} binds {key!r} to the reserved 'load_phase' symbol; only a lane's chain stage may bind cfg_load"
                )

    _stray(composition.partitioner, allowed=False)
    if composition.front_unpack is not None:
        for key, value in composition.front_unpack.config.items():
            if value == "load_phase" and key != "cfg_bypass":
                raise ScanCompositionError(
                    f"front unpacker {composition.front_unpack.module!r} binds {key!r} to the reserved 'load_phase' symbol; only cfg_bypass may"
                )
    _stray(composition.front_gearbox, allowed=False)
    # a branched lane binds no load phase (_validate_branched_lanes): it is a
    # loadless lane here
    for lane in composition.lanes:
        if lane.branches:
            continue
        _stray(lane.sink, allowed=False)
        _stray(lane.partition, allowed=False)
        for stage in lane.chain:
            _stray(stage, allowed=True)
        loads = [stage.module for stage in lane.chain if _binds_load(stage)]
        if len(loads) > 1:
            raise ScanCompositionError(f"a lane takes one load core, not {loads}: the LOAD image is bypassed to the first only")
    load_lanes = sum(1 for lane in composition.lanes if not lane.branches and any(_binds_load(stage) for stage in lane.chain))
    if not load_lanes and _bypasses_load(composition.front_unpack):
        raise ScanCompositionError("the front unpacker binds cfg_bypass to 'load_phase', but no lane loads an image")
    if load_lanes:
        if load_lanes != len(composition.lanes) and not composition.lane_enable:
            raise ScanCompositionError(
                f"a two-phase composition must bind cfg_load to 'load_phase' at a chain stage of EVERY lane "
                f"({load_lanes} of {len(composition.lanes)} lanes do); a loadless lane would misread the LOAD image as rows"
            )
        if composition.partitioner is not None:
            raise ScanCompositionError("a two-phase composition cannot use a shared partitioner: the LOAD image must broadcast to every lane")
        if composition.front_unpack is not None and not _bypasses_load(composition.front_unpack):
            raise ScanCompositionError(
                "a two-phase composition's front unpacker must bind cfg_bypass to 'load_phase': unpacking would re-slice the LOAD image words"
            )
        for lane in composition.lanes:
            if lane.partition is not None and any(_binds_load(stage) for stage in lane.chain):
                raise ScanCompositionError(
                    f"a two-phase composition cannot use per-lane partition filters: {lane.partition.module!r} would filter the LOAD image"
                )


def _validate_branched_lanes(composition: ScanComposition) -> None:
    """The shape a split can take: two or more branches, each a sink
    segment or a further split behind a trunk of its own, with no partition
    filter below a lane's root. A branched lane rides the 64-bit record
    stream, and the lane enable and the config registers are addressed by
    lane, so neither reaches into a tree; a LOAD image does not split."""
    if composition.wide_lane:
        raise ScanCompositionError("a wide lane does not branch")
    if composition.lane_enable:
        raise ScanCompositionError("the lane enable is one bit per lane; a composition with a branched lane takes none")

    for core in (core for lane in composition.lanes for core in _tree_cores(lane)):
        if core.config_registers:
            raise ScanCompositionError(f"core {core.module!r} takes no config registers: a composition with a branched lane has none")

    def check(segment: Lane, root: bool) -> None:
        for core in segment.cores:
            if "load_phase" in core.config.values():
                raise ScanCompositionError(f"core {core.module!r} binds 'load_phase' in a branched lane; a LOAD image does not split")
        if not root and segment.cores and segment.cores[0].lane_partition:
            raise ScanCompositionError(f"branch core {segment.cores[0].module!r} is a partition filter; only a lane's own trunk takes one")
        if not segment.branches:
            if not segment.cores or not segment.count_port:
                raise ScanCompositionError("a branch ends in a sink that names its count port, or splits again")
            return
        if segment.count_port is not None:
            raise ScanCompositionError("a branched segment has no sink, so it names no count port")
        if len(segment.branches) < 2:
            raise ScanCompositionError("a split needs at least two branches")
        if not root and not segment.cores:
            raise ScanCompositionError("a branch that splits again needs a trunk of its own")
        for branch in segment.branches:
            check(branch, root=False)

    for lane in composition.lanes:
        check(lane, root=True)


_SIZED_LITERAL = re.compile(r"(\d+)'[bdh][0-9a-fA-F_]+")
# the debug words the top decodes at the end of its window
_DEBUG_REGISTER_BASE = 0xFC0


def _config_register_instances(composition: ScanComposition) -> list[tuple[str, CoreInstance]]:
    """Every core that may carry config registers, under the name its
    instance has in the top: the front unpack and each lane's cores."""
    instances: list[tuple[str, CoreInstance]] = []
    if composition.front_unpack is not None:
        instances.append(("front_unpack", composition.front_unpack))
    # no lane core carries a config register beside a branched lane
    # (_validate_branched_lanes), so here every lane is one window
    for i, lane in enumerate(composition.lanes):
        if lane.branches:
            continue
        if lane.partition is not None:
            instances.append((f"partition_{i}", lane.partition))
        instances.extend((f"chain_{i}_{j}", stage) for j, stage in enumerate(lane.chain))
        instances.append((f"sink_{i}", lane.sink))
    return instances


def _config_registers(composition: ScanComposition) -> list[tuple[str, int, str, int]]:
    """(signal, width, reset literal, window offset) of each config
    register, in instance order."""
    registers = []
    for instance, core in _config_register_instances(composition):
        for port, offset in core.config_registers.items():
            registers.append((f"{instance}_{port}", _config_register_width(instance, core, port), core.config[port], offset))
    return registers


def _config_register_width(instance: str, core: CoreInstance, port: str) -> int:
    """The width of the register behind ``port``, read from the sized
    literal the port is bound to."""
    literal = core.config.get(port)
    if literal is None:
        raise ScanCompositionError(f"{instance}: config register {port!r} names no config port of {core.module!r}")
    match = _SIZED_LITERAL.fullmatch(literal)
    if match is None:
        raise ScanCompositionError(f"{instance}: {port!r} is bound to {literal!r}; a config register resets to a sized literal such as 32'd8766")
    return int(match[1])


def _validate_config_registers(composition: ScanComposition) -> None:
    for core in (composition.partitioner, composition.front_gearbox):
        if core is not None and core.config_registers:
            raise ScanCompositionError(f"core {core.module!r} takes no config registers: only the front unpack and lane cores do")
    floor = composition.registers.lane_register(len(_windows(composition)), 0)
    taken: dict[int, str] = {}
    for instance, core in _config_register_instances(composition):
        for port, offset in core.config_registers.items():
            words = (_config_register_width(instance, core, port) + 31) // 32
            if offset % 4 or offset < floor or offset + 4 * words > _DEBUG_REGISTER_BASE:
                raise ScanCompositionError(
                    f"{instance}: {port!r} at {offset:#x} must be word-aligned between the lane block's end ({floor:#x}) and {_DEBUG_REGISTER_BASE:#x}"
                )
            for word in range(offset, offset + 4 * words, 4):
                if word in taken:
                    raise ScanCompositionError(f"{instance}: {port!r} and {taken[word]} both decode {word:#x}")
                taken[word] = f"{instance} {port!r}"


def _config_register_decls_sv(composition: ScanComposition) -> str:
    return "".join(f"    reg [{width - 1}:0] {signal};\n" for signal, width, _literal, _offset in _config_registers(composition))


def _config_register_reset_sv(composition: ScanComposition) -> str:
    return "".join(f"            {signal} <= {literal};\n" for signal, _width, literal, _offset in _config_registers(composition))


def _config_register_words(composition: ScanComposition) -> list[tuple[int, str, int]]:
    """(window offset, the register slice that word holds, the slice's
    width) of every word."""
    words = []
    for signal, width, _literal, offset in _config_registers(composition):
        for low in range(0, width, 32):
            high = min(width, low + 32) - 1
            words.append((offset + low // 8, f"{signal}[{high}:{low}]", high - low + 1))
    return words


def _config_register_write_cases_sv(composition: ScanComposition) -> str:
    return "".join(
        f"                    12'h{offset:03X}: {slice_} <= write_data[{bits - 1}:0];\n"
        for offset, slice_, bits in _config_register_words(composition)
    )


def _config_register_read_cases_sv(composition: ScanComposition) -> str:
    # leading newline, so a composition without registers leaves the read
    # block as it was
    return "".join(
        f"\n                    12'h{offset:03X}: s_axi_rdata <= {_zero_extended(slice_, bits)};"
        for offset, slice_, bits in _config_register_words(composition)
    )


def _zero_extended(signal: str, bits: int) -> str:
    """``signal`` (``bits`` wide, at most 32) as 32 bits of read data."""
    return signal if bits == 32 else f"{{{32 - bits}'d0, {signal}}}"


def _lane_on(composition: ScanComposition, i: int) -> str | None:
    """The signal that says lane ``i`` runs this job, when the composition
    carries a lane enable."""
    return f"lane_enable[{i}]" if composition.lane_enable else None


_DEFAULT_GENERATED_BY = "dau_build.scan_composition.generate_scan_composition_top_sv"


def _s_axi_lite_ports_sv() -> str:
    """The AXI-Lite register aperture port block (16-bit BAR-offset
    addressing per the stream-job contract)."""
    return """    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI AWADDR" *)
    (* X_INTERFACE_PARAMETER = "XIL_INTERFACENAME S_AXI, PROTOCOL AXI4LITE, DATA_WIDTH 32, ADDR_WIDTH 16, HAS_BURST 0, HAS_LOCK 0, HAS_PROT 0, HAS_CACHE 0, HAS_QOS 0, HAS_REGION 0, HAS_WSTRB 1, HAS_BRESP 1, HAS_RRESP 1" *)
    input wire [15:0] s_axi_awaddr,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI AWVALID" *)
    input wire s_axi_awvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI AWREADY" *)
    output reg s_axi_awready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI WDATA" *)
    input wire [31:0] s_axi_wdata,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI WSTRB" *)
    input wire [3:0] s_axi_wstrb,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI WVALID" *)
    input wire s_axi_wvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI WREADY" *)
    output reg s_axi_wready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI BRESP" *)
    output wire [1:0] s_axi_bresp,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI BVALID" *)
    output reg s_axi_bvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI BREADY" *)
    input wire s_axi_bready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI ARADDR" *)
    input wire [15:0] s_axi_araddr,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI ARVALID" *)
    input wire s_axi_arvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI ARREADY" *)
    output reg s_axi_arready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI RDATA" *)
    output reg [31:0] s_axi_rdata,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI RRESP" *)
    output wire [1:0] s_axi_rresp,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI RVALID" *)
    output reg s_axi_rvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI RREADY" *)
    input wire s_axi_rready,"""


def _m_axi_read_ports_sv(*, iface: str, prefix: str, addr_width: int, data_width: int, burst_beats: int) -> str:
    """The AR/R read-channel ports of one AXI4 memory master."""
    return f"""    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 {iface} ARADDR" *)
    (* X_INTERFACE_PARAMETER = "XIL_INTERFACENAME {iface}, PROTOCOL AXI4, DATA_WIDTH {data_width}, ADDR_WIDTH {addr_width}, HAS_BURST 1, HAS_LOCK 0, HAS_PROT 0, HAS_CACHE 0, HAS_QOS 0, HAS_REGION 0, HAS_WSTRB 1, HAS_BRESP 1, HAS_RRESP 1, MAX_BURST_LENGTH {burst_beats}, SUPPORTS_NARROW_BURST 0" *)
    output wire [{addr_width - 1}:0] {prefix}araddr,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 {iface} ARLEN" *)
    output wire [7:0] {prefix}arlen,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 {iface} ARSIZE" *)
    output wire [2:0] {prefix}arsize,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 {iface} ARBURST" *)
    output wire [1:0] {prefix}arburst,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 {iface} ARVALID" *)
    output wire {prefix}arvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 {iface} ARREADY" *)
    input wire {prefix}arready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 {iface} RDATA" *)
    input wire [{data_width - 1}:0] {prefix}rdata,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 {iface} RRESP" *)
    input wire [1:0] {prefix}rresp,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 {iface} RLAST" *)
    input wire {prefix}rlast,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 {iface} RVALID" *)
    input wire {prefix}rvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 {iface} RREADY" *)
    output wire {prefix}rready"""


def _m_axi_write_ports_sv(*, iface: str, prefix: str, addr_width: int, burst_beats: int, declare_iface: bool, data_width: int = 64) -> str:
    """The AW/W/B write-channel ports of one AXI4 memory master. The record
    writers are 64-bit (records are 64-bit words), which is the default
    ``data_width``; a sort job writes rows at its feed width.
    ``declare_iface`` emits the XIL_INTERFACENAME parameter on AWADDR — set
    only when this is a distinct interface (the split ``M_AXI_W``), not the
    shared ``M_AXI`` whose read block already declared it."""
    param = (
        f'\n    (* X_INTERFACE_PARAMETER = "XIL_INTERFACENAME {iface}, PROTOCOL AXI4, DATA_WIDTH {data_width}, ADDR_WIDTH {addr_width}, HAS_BURST 1, HAS_LOCK 0, HAS_PROT 0, HAS_CACHE 0, HAS_QOS 0, HAS_REGION 0, HAS_WSTRB 1, HAS_BRESP 1, HAS_RRESP 1, MAX_BURST_LENGTH {burst_beats}, SUPPORTS_NARROW_BURST 0" *)'
        if declare_iface
        else ""
    )
    return f"""    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 {iface} AWADDR" *){param}
    output wire [{addr_width - 1}:0] {prefix}awaddr,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 {iface} AWLEN" *)
    output wire [7:0] {prefix}awlen,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 {iface} AWSIZE" *)
    output wire [2:0] {prefix}awsize,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 {iface} AWBURST" *)
    output wire [1:0] {prefix}awburst,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 {iface} AWVALID" *)
    output wire {prefix}awvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 {iface} AWREADY" *)
    input wire {prefix}awready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 {iface} WDATA" *)
    output wire [{data_width - 1}:0] {prefix}wdata,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 {iface} WSTRB" *)
    output wire [{data_width // 8 - 1}:0] {prefix}wstrb,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 {iface} WLAST" *)
    output wire {prefix}wlast,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 {iface} WVALID" *)
    output wire {prefix}wvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 {iface} WREADY" *)
    input wire {prefix}wready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 {iface} BRESP" *)
    input wire [1:0] {prefix}bresp,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 {iface} BVALID" *)
    input wire {prefix}bvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 {iface} BREADY" *)
    output wire {prefix}bready"""


def _m_axi_ports_sv(*, addr_width: int, burst_beats: int, data_width: int = 64) -> str:
    """The AXI4 memory-master port block. At data_width=64 a SINGLE shared
    ``M_AXI`` carries read and write (byte-identical to the classic top). At
    128/256/512 the read master splits off: a wide read-only ``M_AXI_R`` (the
    burst reader's DATA_WIDTH) plus the narrow write-only ``M_AXI_W`` (the
    64-bit record writers), so a wide DDR read never forces narrow writes on a
    wide bus. The two connect to the MIG through the memory smartconnect."""
    if data_width == 64:
        read = _m_axi_read_ports_sv(iface="M_AXI", prefix="m_axi_", addr_width=addr_width, data_width=64, burst_beats=burst_beats)
        write = _m_axi_write_ports_sv(iface="M_AXI", prefix="m_axi_", addr_width=addr_width, burst_beats=burst_beats, declare_iface=False)
        return read + ",\n" + write
    read = _m_axi_read_ports_sv(iface="M_AXI_R", prefix="m_axi_r_", addr_width=addr_width, data_width=data_width, burst_beats=burst_beats)
    write = _m_axi_write_ports_sv(iface="M_AXI_W", prefix="m_axi_w_", addr_width=addr_width, burst_beats=burst_beats, declare_iface=True)
    return read + ",\n" + write


def _register_localparams_sv(offsets: Sequence[tuple[str, int]]) -> str:
    """Window-relative register-decode localparams. Only addr[11:0] selects
    a register: the window sits at a 4 KiB-aligned BAR offset, so full-width
    compares against the raw offsets would never match on hardware."""
    return "\n".join(f"    localparam [11:0] ADDR_{name} = 12'h{value:03X};" for name, value in offsets)


def _axi_lite_decode_wires_sv() -> str:
    """Wire declarations for the shared AXI-Lite register decode."""
    return """    wire write_fire;
    wire read_fire;
    reg write_pending;
    reg [11:0] write_addr;
    reg [31:0] write_data;
    reg read_pending;
    reg [11:0] read_addr;
    wire [31:0] identity_rdata;
    wire [31:0] reset_request_unused;"""


def _axi_lite_decode_assigns_sv() -> str:
    """Single-outstanding AXI-Lite decode: a write wins over a concurrent
    read; responses are always OKAY. A write and a read are each accepted,
    then applied or answered a cycle later from the latched address (see the
    register process)."""
    return """    assign write_fire = !s_axi_bvalid && !write_pending && s_axi_awvalid && s_axi_wvalid;
    assign read_fire = !write_fire && !s_axi_rvalid && !read_pending && s_axi_arvalid;
    assign s_axi_bresp = 2'b00;
    assign s_axi_rresp = 2'b00;"""


def _identity_registers_instance_sv() -> str:
    """The read-only identity/capability register file that backs the
    default read path (capability words parameterized at the top).

    The caller-supplied ``dau_identity_registers`` module must accept the
    four capability parameters (register map 0.2) — an older identity
    block that only knows OPERATOR_BITMAP rejects the parameter override
    at elaboration."""
    return """    dau_identity_registers #(
        .PLATFORM_ID(PLATFORM_ID),
        .OPERATOR_BITMAP(OPERATOR_BITMAP),
        .LANE_COUNT(LANE_COUNT),
        .HOST_OPCODE_BITMAP(HOST_OPCODE_BITMAP),
        .SORT_CAPACITY(SORT_CAPACITY),
        .BUILD_ID(BUILD_ID)
    ) identity_registers (
        .addr({4'h0, read_addr}),
        .wen(1'b0),
        .wdata(32'd0),
        .reset_request(reset_request_unused),
        .rdata(identity_rdata)
    );"""


def _axi_lite_register_process_sv(
    *,
    write_default_comment: str,
    reset_extra: str = "",
    tick_extra: str = "",
    write_cases_extra: str = "",
    read_cases_extra: str = "",
) -> str:
    """The AXI-Lite register process shared by every register-windowed top:
    handshake reset, the JOB_CONTROL start pulse, and the
    JOB_STATUS/LAST_ERROR status-glue readback. Callers splice in their
    register cases; every extra carries its own trailing newline.

    A read takes two cycles: the address is latched when the read is
    accepted, and the data is selected from the latched address the cycle
    after. The address arrives from the interconnect on the faster XDMA
    clock, so selecting from it directly left the decode and the register
    mux half a job-clock period, which a 44-lane design missed by 0.27 ns.

    A write takes two cycles for the same reason: the address and data are
    latched when the write is accepted, and the register is written (and the
    response raised) the cycle after. Decoding the interconnect's address
    straight into the config registers' enables missed 125 MHz by 0.19 ns in
    a five-query design."""
    return f"""    always @(posedge s_axi_aclk) begin
        if (!s_axi_aresetn) begin
            s_axi_awready <= 1'b0;
            s_axi_wready <= 1'b0;
            s_axi_bvalid <= 1'b0;
            s_axi_arready <= 1'b0;
            s_axi_rdata <= 32'h0000_0000;
            s_axi_rvalid <= 1'b0;
            write_pending <= 1'b0;
            write_addr <= 12'd0;
            write_data <= 32'd0;
            read_pending <= 1'b0;
            read_addr <= 12'd0;
{reset_extra}        end else begin
            job_start <= 1'b0;
{tick_extra}            s_axi_awready <= write_fire;
            s_axi_wready <= write_fire;
            s_axi_arready <= read_fire;

            if (write_fire) begin
                write_addr <= s_axi_awaddr[11:0];
                write_data <= s_axi_wdata;
                write_pending <= 1'b1;
            end
            if (write_pending) begin
                s_axi_bvalid <= 1'b1;
                write_pending <= 1'b0;
                case (write_addr)
                    ADDR_JOB_CONTROL: job_start <= write_data[0];
{write_cases_extra}                    default: ;  // {write_default_comment}
                endcase
            end else if (s_axi_bvalid && s_axi_bready) begin
                s_axi_bvalid <= 1'b0;
            end

            if (read_fire) begin
                read_addr <= s_axi_araddr[11:0];
                read_pending <= 1'b1;
            end
            if (read_pending) begin
                case (read_addr)
                    ADDR_JOB_CONTROL: s_axi_rdata <= 32'd0;
                    ADDR_JOB_STATUS: s_axi_rdata <= {{28'd0, job_error, job_done, job_busy, !job_busy}};
                    ADDR_LAST_ERROR: s_axi_rdata <= {{24'd0, job_error_code}};
{read_cases_extra}                    default: s_axi_rdata <= identity_rdata;
                endcase
                s_axi_rvalid <= 1'b1;
                read_pending <= 1'b0;
            end else if (s_axi_rvalid && s_axi_rready) begin
                s_axi_rvalid <= 1'b0;
            end
        end
    end"""


def _core_config_binds_sv(core: CoreInstance, instance: str = "") -> str:
    """Config-port bindings for a core instance: a port with a config
    register binds to that register, the rest to their literals."""
    return "".join(f"        .{port}({f'{instance}_{port}' if port in core.config_registers else value}),\n" for port, value in core.config.items())


def _core_param_override_sv(core: CoreInstance) -> str:
    """A SystemVerilog module-parameter override for a core instance
    (``dau_int32_X #(.KEY_SPACE(6000000)) inst (...)``), inserted between the
    module name and the instance name. Empty string when the core carries no
    params — a param-less core emits byte-identically to before the
    module-parameter channel, so every existing golden stays green."""
    if not core.params:
        return ""
    binds = ",\n".join(f"        .{name}({value})" for name, value in core.params.items())
    return f" #(\n{binds}\n    )"


def _wide_lane_source(composition: ScanComposition) -> tuple[int, str]:
    """The stream a WIDE lane actually consumes: width, and the signal prefix.

    Straight off the reader that is ``scan_*`` at ``data_width``. Behind a
    packed front unpacker it is ``feed_*`` at the unpacker's OUT_WIDTH --
    data_width there is the PACKED read and is half as wide, so wiring the
    lane to scan_* would feed it packed rows as though they were quad rows.
    The unpacker also already drives ``scan_ready``, so a lane driving it too
    would be a second driver on the same net.
    """
    if composition.front_unpack is not None:
        return _front_stream_width(composition), "feed"
    return composition.data_width, "scan"


def _wide_direct(composition: ScanComposition) -> bool:
    """Whether a single wide lane takes the stream with no fan-out placed."""
    return composition.wide_lane and len(composition.lanes) == 1


def _lane_front_sv(composition: ScanComposition, i: int, *, clk: str = "s_axi_aclk", tag: str | None = None) -> str:
    """The lane front for lane ``i``: tap the shared partitioner's per-lane
    stream, tap the broadcast directly (filterless lane), or instantiate the
    lane's partition filter off the broadcast. ``tag`` suffixes the wires it
    drives: the lane's window, or for a branched lane its root split
    (``n<split>``)."""
    lane = composition.lanes[i]
    t = str(i) if tag is None else tag
    # a disabled lane takes nothing and holds nothing back: its tap reads
    # ready, so the lanes that run are not stalled by it
    lane_on = _lane_on(composition, i)
    on, off = (f" && {lane_on}", f" || !{lane_on}") if lane_on else ("", "")
    if composition.wide_lane and len(composition.lanes) == 1:
        _, src = _wide_lane_source(composition)
        return f"""    assign filt_out_valid_{t} = {src}_valid{on};
    assign {src}_ready = filt_out_ready_{t}{off};
    assign filt_out_data_{t} = {src}_data;
    assign filt_out_last_{t} = {src}_last;
    assign filt_status_valid_{t} = 1'b0;
    assign filt_status_ready_{t} = 1'b0;
    assign filt_status_error_{t} = 1'b0;
    assign filt_status_error_code_{t} = 8'd0;
"""
    if composition.partitioner is not None:
        return f"""    assign filt_out_valid_{t} = part_out_valid[{i}];
    assign part_out_ready[{i}] = filt_out_ready_{t};
    assign filt_out_data_{t} = part_out_data[{64 * (i + 1) - 1}:{64 * i}];
    assign filt_out_last_{t} = part_out_last[{i}];
    assign filt_status_valid_{t} = part_status_valid[{i}];
    assign filt_status_error_{t} = part_status_error[{i}];
    assign filt_status_error_code_{t} = part_status_error_code[{8 * (i + 1) - 1}:{8 * i}];
    assign part_status_ready[{i}] = filt_status_ready_{t};
"""
    if lane.partition is None:
        return f"""    assign filt_out_valid_{t} = bcast_valid[{i}]{on};
    assign bcast_ready[{i}] = filt_out_ready_{t}{off};
    assign filt_out_data_{t} = bcast_data;
    assign filt_out_last_{t} = bcast_last;
    assign filt_status_valid_{t} = 1'b0;
    assign filt_status_error_{t} = 1'b0;
    assign filt_status_error_code_{t} = 8'd0;
"""
    gate = (
        f"""    wire partition_ready_{t};
    assign bcast_ready[{i}] = partition_ready_{t}{off};
"""
        if lane_on
        else ""
    )
    partition_ready = f"partition_ready_{t}" if lane_on else f"bcast_ready[{i}]"
    return f"""{gate}    {lane.partition.module}{_core_param_override_sv(lane.partition)} partition_{t} (
        .clk({clk}),
        .rst(lane_rst),
{_core_config_binds_sv(lane.partition, f"partition_{t}")}        .input_valid(bcast_valid[{i}]{on}),
        .input_ready({partition_ready}),
        .input_data(bcast_data),
        .input_last(bcast_last),
        .output_valid(filt_out_valid_{t}),
        .output_ready(filt_out_ready_{t}),
        .output_data(filt_out_data_{t}),
        .output_last(filt_out_last_{t}),
        .status_valid(filt_status_valid_{t}),
        .status_ready(filt_status_ready_{t}),
        .status_error(filt_status_error_{t}),
        .status_error_code(filt_status_error_code_{t})
    );
"""


def _fused_chain_status_glue_sv(composition: ScanComposition, i: int, draining: list[int], *, clk: str, rst: str, start: str) -> str:
    """Status glue for a lane whose chain fuses terminal-shaped stages.

    Each draining stage's status is accepted unconditionally (``ready`` tied
    high), so its success close-out is consumed the cycle it appears and the
    stage rearms for the next job — the lane still presents exactly ONE
    close-out (the terminal's), which is what the record writer's done waits
    on. A draining stage's ERROR is latched into a per-lane register and
    overrides the lane status, so a fused-away failure is never silently
    swallowed; the latch clears on the job-start pulse the register block
    already drives (``job_start``), making the protocol multi-job safe.
    Silent stages keep the ordinary upstream-first mux beneath the latch."""
    lane = _windows(composition)[i].segment
    front_filtered = _front_filtered(composition, i)
    silent = [j for j in range(len(lane.chain)) if j not in draining]
    stems = (["filt"] if front_filtered else []) + [f"chain{j}" for j in silent]

    # a draining stage's status is consumed the cycle it appears, so an error
    # missed here is gone for good: CAPTURE OUTRANKS the per-job clear. An
    # error coinciding with job_start belongs to the job just ending and is
    # carried into the new job's status rather than silently dropped — a loud
    # failure on the next job beats a clean report over a corrupt one.
    raising = " || ".join(f"(chain{j}_status_valid_{i} && chain{j}_status_error_{i})" for j in draining)
    # THE EMPTY-BATCH CLOSE. A draining stage that produced NO output (an
    # all-miss as-of join, a filter that kept nothing) starves everything
    # downstream: no row means no output_last, so no downstream stage — and
    # not the terminal — ever closes, and the record writer would wait
    # forever. That stage's own close-out is the only end-of-batch evidence
    # in the lane, so when it closes empty the lane closes with it. Tracked
    # per stage: `saw_out` sets on the stage's first output beat and clears
    # per job. Only the most upstream empty stage can fire (a starved
    # downstream stage never closes at all), so the lane still presents one
    # close-out.
    lines = [
        f"    reg fused_err_{i};",
        f"    reg [7:0] fused_err_code_{i};",
        f"    always @(posedge {clk}) begin",
        f"        if ({rst}) begin",
        f"            fused_err_{i} <= 1'b0;",
        f"            fused_err_code_{i} <= 8'd0;",
        f"        end else if (!fused_err_{i} && ({raising})) begin",
        f"            fused_err_{i} <= 1'b1;",
    ]
    for index, j in enumerate(draining):
        keyword = "if" if index == 0 else "else if"
        lines.append(f"            {keyword} (chain{j}_status_valid_{i} && chain{j}_status_error_{i}) begin")
        lines.append(f"                fused_err_code_{i} <= chain{j}_status_error_code_{i};")
        lines.append("            end")
    lines.append(f"        end else if ({start}) begin")
    lines.append(f"            fused_err_{i} <= 1'b0;")
    lines.append(f"            fused_err_code_{i} <= 8'd0;")
    lines.append("        end")
    lines.append("    end")

    # the draining stages accept their own status immediately
    for j in draining:
        lines.append(f"    assign chain{j}_status_ready_{i} = 1'b1;")

    # per-stage output-seen tracking and the empty-close pulse
    for j in draining:
        lines.append(f"    reg saw_out_{i}_{j};")
        lines.append(f"    reg empty_close_{i}_{j};")
    lines.append(f"    always @(posedge {clk}) begin")
    lines.append(f"        if ({rst}) begin")
    for j in draining:
        lines.append(f"            saw_out_{i}_{j} <= 1'b0;")
        lines.append(f"            empty_close_{i}_{j} <= 1'b0;")
    lines.append(f"        end else if ({start}) begin")
    for j in draining:
        lines.append(f"            saw_out_{i}_{j} <= 1'b0;")
        lines.append(f"            empty_close_{i}_{j} <= 1'b0;")
    lines.append("        end else begin")
    for j in draining:
        lines.append(f"            if (chain{j}_out_valid_{i} && chain{j}_out_ready_{i}) begin")
        lines.append(f"                saw_out_{i}_{j} <= 1'b1;")
        lines.append("            end")
        lines.append(
            f"            if (chain{j}_status_valid_{i} && !chain{j}_status_error_{i} && !saw_out_{i}_{j}"
            f" && !(chain{j}_out_valid_{i} && chain{j}_out_ready_{i})) begin"
        )
        lines.append(f"                empty_close_{i}_{j} <= 1'b1;")
        lines.append("            end")
    lines.append("        end")
    lines.append("    end")
    empty_close = " || ".join(f"empty_close_{i}_{j}" for j in draining)
    lines.append(f"    wire fused_empty_close_{i} = {empty_close};")

    # beneath the latch, the silent stages and the terminal keep the
    # upstream-first mux (the pending-order rule the chain contract defines)
    valids = " || ".join(f"{stem}_status_valid_{i}" for stem in stems)
    base_valid = f"sink_status_valid_{i}" + (f" || {valids}" if stems else "")
    error_mux = f"sink_status_error_{i}"
    code_mux = f"sink_status_error_code_{i}"
    for stem in reversed(stems):
        error_mux = f"{stem}_status_valid_{i} ? {stem}_status_error_{i} : {error_mux}"
        code_mux = f"{stem}_status_valid_{i} ? {stem}_status_error_code_{i} : {code_mux}"
    lines.append(f"    assign unit_status_valid_{i} = fused_err_{i} || fused_empty_close_{i} || ({base_valid});")
    lines.append(f"    assign unit_status_error_{i} = fused_err_{i} ? 1'b1 : ({error_mux});")
    lines.append(f"    assign unit_status_error_code_{i} = fused_err_{i} ? fused_err_code_{i} : ({code_mux});")

    upstream: list[str] = []
    for stem in stems:
        gate = "".join(f" && !{name}_status_valid_{i}" for name in upstream)
        lines.append(f"    assign {stem}_status_ready_{i} = unit_status_ready_{i}{gate} && {stem}_status_valid_{i};")
        upstream.append(stem)
    gate = "".join(f" && !{name}_status_valid_{i}" for name in upstream)
    lines.append(f"    assign sink_status_ready_{i} = unit_status_ready_{i}{gate};")
    return "\n".join(lines) + "\n"


def _lane_status_glue_sv(
    composition: ScanComposition, i: int, *, clk: str = "s_axi_aclk", rst: str = "!s_axi_aresetn", start: str = "job_start"
) -> str:
    """The per-unit status mux for lane ``i``: a filterless lane forwards
    the core status; a filtered lane muxes the partition status (which
    wins) over the core status; a chained lane muxes every stage's status
    upstream-first (the most upstream pending status wins, and each stage's
    ready fires only when nothing upstream of it is pending)."""
    lane = _windows(composition)[i].segment
    front_filtered = _front_filtered(composition, i)
    if lane.chain:
        # the FUSED-CHAIN protocol: a chain stage that closes out on success is
        # terminal-shaped fused mid-lane (as-of join, grouped aggregator). Its
        # status is drained every batch (accepted the cycle it is raised, so it
        # rearms for the next job) and only its ERRORS latch into the lane
        # status; the terminal core remains the lane's one close-out. Silent
        # stages keep the byte-identical upstream-first mux.
        draining = [j for j, stage in enumerate(lane.chain) if stage.closes_out]
        if draining:
            return _fused_chain_status_glue_sv(composition, i, draining, clk=clk, rst=rst, start=start)
        stems = (["filt"] if front_filtered else []) + [f"chain{j}" for j in range(len(lane.chain))]
        valids = " || ".join(f"{stem}_status_valid_{i}" for stem in stems)
        error_mux = f"sink_status_error_{i}"
        code_mux = f"sink_status_error_code_{i}"
        for stem in reversed(stems):
            error_mux = f"{stem}_status_valid_{i} ? {stem}_status_error_{i} : {error_mux}"
            code_mux = f"{stem}_status_valid_{i} ? {stem}_status_error_code_{i} : {code_mux}"
        lines = [
            f"    assign unit_status_valid_{i} = sink_status_valid_{i} || {valids};",
            f"    assign unit_status_error_{i} = {error_mux};",
            f"    assign unit_status_error_code_{i} = {code_mux};",
        ]
        upstream: list[str] = []
        for stem in stems:
            gate = "".join(f" && !{name}_status_valid_{i}" for name in upstream)
            lines.append(f"    assign {stem}_status_ready_{i} = unit_status_ready_{i}{gate} && {stem}_status_valid_{i};")
            upstream.append(stem)
        gate = "".join(f" && !{name}_status_valid_{i}" for name in upstream)
        lines.append(f"    assign sink_status_ready_{i} = unit_status_ready_{i}{gate};")
        return "\n".join(lines) + "\n"
    if not front_filtered:
        return f"""    assign unit_status_valid_{i} = sink_status_valid_{i};
    assign unit_status_error_{i} = sink_status_error_{i};
    assign unit_status_error_code_{i} = sink_status_error_code_{i};
    assign sink_status_ready_{i} = unit_status_ready_{i};
"""
    return f"""    assign unit_status_valid_{i} = sink_status_valid_{i} || filt_status_valid_{i};
    assign unit_status_error_{i} = filt_status_valid_{i} ? filt_status_error_{i} : sink_status_error_{i};
    assign unit_status_error_code_{i} = filt_status_valid_{i} ? filt_status_error_code_{i} : sink_status_error_code_{i};
    assign filt_status_ready_{i} = unit_status_ready_{i} && filt_status_valid_{i};
    assign sink_status_ready_{i} = unit_status_ready_{i} && !filt_status_valid_{i};
"""


def _front_filtered(composition: ScanComposition, i: int) -> bool:
    """Whether window ``i``'s front carries a status its glue muxes in: a
    partition filter or the shared partitioner ahead of a linear lane, or
    the latched status of the splits above a branch (``_split_tap_sv``)."""
    window = _windows(composition)[i]
    if window.feed is not None:
        return True
    return not composition.wide_lane and (window.segment.partition is not None or composition.partitioner is not None)


def _lane_chain_wire_decls_sv(composition: ScanComposition, i: int) -> str:
    """Per-chain-stage wire declarations for lane ``i`` (empty for a
    chainless lane, keeping the chainless emission byte-identical)."""
    stream_width = _wide_lane_source(composition)[0] if composition.wide_lane else 64
    return _chain_wire_decls_sv(len(_windows(composition)[i].segment.chain), str(i), stream_width)


def _chain_wire_decls_sv(stages: int, tag: str, stream_width: int = 64) -> str:
    """The stream and status wires of ``stages`` chain stages, suffixed
    ``tag``."""
    i = tag
    return "".join(
        f"""    wire chain{j}_out_valid_{i};
    wire chain{j}_out_ready_{i};
    wire [{stream_width - 1}:0] chain{j}_out_data_{i};
    wire chain{j}_out_last_{i};
    wire chain{j}_status_valid_{i};
    wire chain{j}_status_ready_{i};
    wire chain{j}_status_error_{i};
    wire [7:0] chain{j}_status_error_code_{i};
"""
        for j in range(stages)
    )


def _lane_wire_decls_sv(composition: ScanComposition) -> str:
    """Per-lane internal wire declarations (lane front, chain stages, core,
    status glue, writer, and the latched count register)."""
    addr_width = composition.addr_width
    stream_width = _wide_lane_source(composition)[0] if composition.wide_lane else 64
    windows = "\n".join(
        f"""    wire filt_out_valid_{i};
    wire filt_out_ready_{i};
    wire [{stream_width - 1}:0] filt_out_data_{i};
    wire filt_out_last_{i};
    wire filt_status_valid_{i};
    wire filt_status_ready_{i};
    wire filt_status_error_{i};
    wire [7:0] filt_status_error_code_{i};
{_lane_chain_wire_decls_sv(composition, i)}    wire sink_out_valid_{i};
    wire sink_out_ready_{i};
    wire [63:0] sink_out_data_{i};
    wire sink_out_last_{i};
    wire sink_status_valid_{i};
    wire sink_status_ready_{i};
    wire sink_status_error_{i};
    wire [7:0] sink_status_error_code_{i};
    wire [63:0] sink_bar_count_{i};
    wire unit_status_valid_{i};
    wire unit_status_ready_{i};
    wire unit_status_error_{i};
    wire [7:0] unit_status_error_code_{i};
    wire writer_busy_{i};
    wire writer_done_{i};
    wire writer_error_{i};
    wire [7:0] writer_error_code_{i};
    wire [31:0] lane_result_length_{i};
    wire [{addr_width - 1}:0] wr_awaddr_{i};
    wire [7:0] wr_awlen_{i};
    wire wr_awvalid_{i};
    wire wr_awready_{i};
    wire [63:0] wr_wdata_{i};
    wire wr_wlast_{i};
    wire wr_wvalid_{i};
    wire wr_wready_{i};
    wire wr_bvalid_{i};
    wire wr_bready_{i};
    reg [63:0] lane_bar_count_{i};"""
        for i in range(len(_windows(composition)))
    )
    splits = _tree(composition)[0]
    if not splits:
        return windows
    return windows + "".join(f"\n{_split_wire_decls_sv(split, node)}" for node, split in enumerate(splits))


def _split_wire_decls_sv(split: _Split, node: int) -> str:
    """A split's wires: its trunk's input (``filt_*_n<node>``), trunk
    stages and broadcast outputs."""
    outputs = len(split.segment.branches)
    return f"""    wire filt_out_valid_n{node};
    wire filt_out_ready_n{node};
    wire [63:0] filt_out_data_n{node};
    wire filt_out_last_n{node};
    wire filt_status_valid_n{node};
    wire filt_status_ready_n{node};
    wire filt_status_error_n{node};
    wire [7:0] filt_status_error_code_n{node};
{_chain_wire_decls_sv(len(split.segment.chain), f"n{node}")}    wire [{outputs - 1}:0] split_valid_{node};
    wire [{outputs - 1}:0] split_ready_{node};
    wire [63:0] split_data_{node};
    wire split_last_{node};"""


def _wr_flat_decls_sv(composition: ScanComposition) -> str:
    """The flattened per-lane write-channel bundles toward the write mux."""
    num_lanes = len(_windows(composition))
    addr_width = composition.addr_width
    return f"""    wire [1:0] wr_bresp;
    wire [{num_lanes * addr_width - 1}:0] wr_awaddr_flat;
    wire [{num_lanes * 8 - 1}:0] wr_awlen_flat;
    wire [{num_lanes - 1}:0] wr_awvalid_flat;
    wire [{num_lanes - 1}:0] wr_awready_flat;
    wire [{num_lanes * 64 - 1}:0] wr_wdata_flat;
    wire [{num_lanes - 1}:0] wr_wlast_flat;
    wire [{num_lanes - 1}:0] wr_wvalid_flat;
    wire [{num_lanes - 1}:0] wr_wready_flat;
    wire [{num_lanes - 1}:0] wr_bvalid_flat;
    wire [{num_lanes - 1}:0] wr_bready_flat;"""


def _lane_flat_assigns_sv(composition: ScanComposition) -> str:
    """Per-lane write-channel taps into the flattened mux bundles."""
    addr_width = composition.addr_width
    return "\n".join(
        f"""    assign wr_awaddr_flat[{addr_width * (i + 1) - 1}:{addr_width * i}] = wr_awaddr_{i};
    assign wr_awlen_flat[{8 * (i + 1) - 1}:{8 * i}] = wr_awlen_{i};
    assign wr_awvalid_flat[{i}] = wr_awvalid_{i};
    assign wr_awready_{i} = wr_awready_flat[{i}];
    assign wr_wdata_flat[{64 * (i + 1) - 1}:{64 * i}] = wr_wdata_{i};
    assign wr_wlast_flat[{i}] = wr_wlast_{i};
    assign wr_wvalid_flat[{i}] = wr_wvalid_{i};
    assign wr_wready_{i} = wr_wready_flat[{i}];
    assign wr_bvalid_{i} = wr_bvalid_flat[{i}];
    assign wr_bready_flat[{i}] = wr_bready_{i};"""
        for i in range(len(_windows(composition)))
    )


def _lane_chain_sv(composition: ScanComposition, i: int, *, clk: str) -> str:
    """The ordered chain-stage instances for lane ``i``, each consuming the
    previous stage's row stream (empty for a chainless lane, keeping the
    chainless emission byte-identical)."""
    return _chain_sv(_windows(composition)[i].segment.chain, str(i), clk=clk)


def _chain_sv(stages: Sequence[CoreInstance], tag: str, *, clk: str, instance: str = "chain") -> str:
    """``stages`` in order, the first reading ``filt_out_*_<tag>``, each
    instance named ``<instance>_<tag>_<position>``.

    A load core behind other stages takes the LOAD image past them: while
    ``load_phase`` is set the first stage sees no row, the stage ahead of
    the load core holds its output, and the load core reads the chain's
    input; clear, the chain is wired stage to stage."""
    i = tag
    load = next((j for j, stage in enumerate(stages) if stage.config.get("cfg_load") == "load_phase"), 0)
    parts = []
    if load:
        parts.append(
            f"""    wire ahead_ready_{i};
    wire load_ready_{i};
    assign filt_out_ready_{i} = load_phase ? load_ready_{i} : ahead_ready_{i};
    assign chain{load - 1}_out_ready_{i} = !load_phase && load_ready_{i};

"""
        )
    for j, stage in enumerate(stages):
        upstream = "filt_out" if j == 0 else f"chain{j - 1}_out"
        valid, ready, data, last = (f"{upstream}_{signal}_{i}" for signal in ("valid", "ready", "data", "last"))
        if load and j == 0:
            valid, ready = f"{valid} && !load_phase", f"ahead_ready_{i}"
        elif load and j == load:
            valid = f"load_phase ? filt_out_valid_{i} : {valid}"
            data = f"load_phase ? filt_out_data_{i} : {data}"
            last = f"load_phase ? filt_out_last_{i} : {last}"
            ready = f"load_ready_{i}"
        parts.append(
            f"""    {stage.module}{_core_param_override_sv(stage)} {instance}_{i}_{j} (
        .clk({clk}),
        .rst(lane_rst),
{_core_config_binds_sv(stage, f"{instance}_{i}_{j}")}        .input_valid({valid}),
        .input_ready({ready}),
        .input_data({data}),
        .input_last({last}),
        .output_valid(chain{j}_out_valid_{i}),
        .output_ready(chain{j}_out_ready_{i}),
        .output_data(chain{j}_out_data_{i}),
        .output_last(chain{j}_out_last_{i}),
        .status_valid(chain{j}_status_valid_{i}),
        .status_ready(chain{j}_status_ready_{i}),
        .status_error(chain{j}_status_error_{i}),
        .status_error_code(chain{j}_status_error_code_{i})
    );

"""
        )
    return "".join(parts)


def _lane_sink_upstream(composition: ScanComposition, i: int) -> str:
    """The stream-wire prefix feeding lane ``i``'s terminal core: the lane
    front directly, or the last chain stage."""
    chain = _windows(composition)[i].segment.chain
    return "filt_out" if not chain else f"chain{len(chain) - 1}_out"


def _lane_units_sv(composition: ScanComposition, *, clk: str, writer_rst: str, start: str = "job_start") -> str:
    """Every lane unit: front (partitioner tap / broadcast tap / partition
    filter), chain stages, operator core, status glue, and record writer.
    A branched lane places its splits first, then a unit per sink fed by
    its split."""
    addr_width = composition.addr_width
    burst_beats = composition.burst_beats
    splits, windows = _tree(composition)
    units = "\n\n".join(
        f"""{_window_front_sv(composition, i, clk=clk)}
{_lane_chain_sv(composition, i, clk=clk)}    {windows[i].segment.sink.module}{_core_param_override_sv(windows[i].segment.sink)} sink_{i} (
        .clk({clk}),
        .rst(lane_rst),
{_core_config_binds_sv(windows[i].segment.sink, f"sink_{i}")}        .input_valid({_lane_sink_upstream(composition, i)}_valid_{i}),
        .input_ready({_lane_sink_upstream(composition, i)}_ready_{i}),
        .input_data({_lane_sink_upstream(composition, i)}_data_{i}),
        .input_last({_lane_sink_upstream(composition, i)}_last_{i}),
        .output_valid(sink_out_valid_{i}),
        .output_ready(sink_out_ready_{i}),
        .output_data(sink_out_data_{i}),
        .output_last(sink_out_last_{i}),
        .status_valid(sink_status_valid_{i}),
        .status_ready(sink_status_ready_{i}),
        .status_error(sink_status_error_{i}),
        .status_error_code(sink_status_error_code_{i}),
        .{windows[i].segment.count_port}(sink_bar_count_{i})
    );

{_lane_status_glue_sv(composition, i, clk=clk, rst=writer_rst, start=start)}
    dau_axi_record_writer #(
        .ADDR_WIDTH({addr_width}),
        .BURST_BEATS({burst_beats})
    ) writer_{i} (
        .clk({clk}),
        .rst({writer_rst}),
        .start(unit_start{f" && {_lane_on(composition, i)}" if composition.lane_enable else ""}),
        .output_address(lane_output_address_{i}),
        .busy(writer_busy_{i}),
        .done(writer_done_{i}),
        .error(writer_error_{i}),
        .error_code(writer_error_code_{i}),
        .result_length_bytes(lane_result_length_{i}),
        .m_axi_awaddr(wr_awaddr_{i}),
        .m_axi_awlen(wr_awlen_{i}),
        .m_axi_awsize(),
        .m_axi_awburst(),
        .m_axi_awvalid(wr_awvalid_{i}),
        .m_axi_awready(wr_awready_{i}),
        .m_axi_wdata(wr_wdata_{i}),
        .m_axi_wstrb(),
        .m_axi_wlast(wr_wlast_{i}),
        .m_axi_wvalid(wr_wvalid_{i}),
        .m_axi_wready(wr_wready_{i}),
        .m_axi_bresp(wr_bresp),
        .m_axi_bvalid(wr_bvalid_{i}),
        .m_axi_bready(wr_bready_{i}),
        .record_valid(sink_out_valid_{i}),
        .record_ready(sink_out_ready_{i}),
        .record_data(sink_out_data_{i}),
        .record_last(sink_out_last_{i}),
        .status_valid(unit_status_valid_{i}),
        .status_ready(unit_status_ready_{i}),
        .status_error(unit_status_error_{i}),
        .status_error_code(unit_status_error_code_{i})
    );"""
        for i in range(len(windows))
    )
    if not splits:
        return units
    placed = "\n\n".join(_split_unit_sv(composition, node, clk=clk, rst=writer_rst, start=start) for node in range(len(splits)))
    return f"{placed}\n\n{units}"


def _window_front_sv(composition: ScanComposition, i: int, *, clk: str) -> str:
    """Window ``i``'s front: its lane's front for a lane that does not
    branch, else its port of the split above it (``_split_tap_sv``)."""
    window = _windows(composition)[i]
    if window.feed is None:
        return _lane_front_sv(composition, window.lane, clk=clk, tag=str(i))
    return _split_tap_sv(window.feed, str(i), window.ancestors)


def _split_tap_sv(feed: tuple[int, int], tag: str, ancestors: Sequence[int]) -> str:
    """A branch's front: its port of the broadcast above it, and as its
    front status the latched status of every split above it, the lane's
    root first. A branch ahead of it never sees what it does not pass on,
    so an error or an empty close there is the branch's close too."""
    node, port = feed
    error = " || ".join(f"split_err_{split}" for split in ancestors)
    code = "8'd0"
    for split in reversed(ancestors):
        code = f"split_err_{split} ? split_err_code_{split} : {code}"
    closing = " || ".join(f"split_close_{split}" for split in ancestors)
    return f"""    assign filt_out_valid_{tag} = split_valid_{node}[{port}];
    assign split_ready_{node}[{port}] = filt_out_ready_{tag};
    assign filt_out_data_{tag} = split_data_{node};
    assign filt_out_last_{tag} = split_last_{node};
    assign filt_status_valid_{tag} = {error} || {closing};
    assign filt_status_error_{tag} = {error};
    assign filt_status_error_code_{tag} = {code};
"""


def _split_unit_sv(composition: ScanComposition, node: int, *, clk: str, rst: str, start: str) -> str:
    """One split: its front (the lane's front at a lane's root, else its
    port of the split above it), its trunk, the status latch over both and
    the stream broadcast to its branches.

    Every trunk status is drained the cycle it is raised, as a fused stage's
    is (``_fused_chain_status_glue_sv``): its error latches into
    ``split_err``, and a stage that closes a batch having passed nothing on
    raises ``split_close``, because nothing below it will see the batch
    end. Both hold until the next job starts and reach every sink below
    the split through its front status. The broadcast hands each word to
    every branch and takes the next once all have it."""
    split = _tree(composition)[0][node]
    tag = f"n{node}"
    stages = split.segment.chain
    if split.feed is None:
        front = _lane_front_sv(composition, split.lane, clk=clk, tag=tag)
        stems = ["filt"] if not composition.wide_lane and (split.segment.partition is not None or composition.partitioner is not None) else []
        if not stems:
            front += f"    assign filt_status_ready_{tag} = 1'b0;\n"
    else:
        parent, port = split.feed
        front = f"""    assign filt_out_valid_{tag} = split_valid_{parent}[{port}];
    assign split_ready_{parent}[{port}] = filt_out_ready_{tag};
    assign filt_out_data_{tag} = split_data_{parent};
    assign filt_out_last_{tag} = split_last_{parent};
    assign filt_status_valid_{tag} = 1'b0;
    assign filt_status_ready_{tag} = 1'b0;
    assign filt_status_error_{tag} = 1'b0;
    assign filt_status_error_code_{tag} = 8'd0;
"""
        stems = []
    stems += [f"chain{j}" for j in range(len(stages))]
    lines = []
    if stems:
        raising = " || ".join(f"({stem}_status_valid_{tag} && {stem}_status_error_{tag})" for stem in stems)
        lines += [
            f"    reg split_err_{node};",
            f"    reg [7:0] split_err_code_{node};",
            f"    always @(posedge {clk}) begin",
            f"        if ({rst}) begin",
            f"            split_err_{node} <= 1'b0;",
            f"            split_err_code_{node} <= 8'd0;",
            f"        end else if (!split_err_{node} && ({raising})) begin",
            f"            split_err_{node} <= 1'b1;",
        ]
        for index, stem in enumerate(stems):
            keyword = "if" if index == 0 else "else if"
            lines += [
                f"            {keyword} ({stem}_status_valid_{tag} && {stem}_status_error_{tag}) begin",
                f"                split_err_code_{node} <= {stem}_status_error_code_{tag};",
                "            end",
            ]
        lines += [
            f"        end else if ({start}) begin",
            f"            split_err_{node} <= 1'b0;",
            f"            split_err_code_{node} <= 8'd0;",
            "        end",
            "    end",
        ]
        for stem in stems:
            lines += [f"    assign {stem}_status_ready_{tag} = 1'b1;", f"    reg saw_out_{tag}_{stem};", f"    reg empty_close_{tag}_{stem};"]
        lines += [f"    always @(posedge {clk}) begin", f"        if ({rst} || {start}) begin"]
        for stem in stems:
            lines += [f"            saw_out_{tag}_{stem} <= 1'b0;", f"            empty_close_{tag}_{stem} <= 1'b0;"]
        lines.append("        end else begin")
        for stem in stems:
            fire = f"{stem}_out_valid_{tag} && {stem}_out_ready_{tag}"
            lines += [
                f"            if ({fire}) begin",
                f"                saw_out_{tag}_{stem} <= 1'b1;",
                "            end",
                f"            if ({stem}_status_valid_{tag} && !{stem}_status_error_{tag} && !saw_out_{tag}_{stem} && !({fire})) begin",
                f"                empty_close_{tag}_{stem} <= 1'b1;",
                "            end",
            ]
        lines += ["        end", "    end"]
        lines.append(f"    wire split_close_{node} = {' || '.join(f'empty_close_{tag}_{stem}' for stem in stems)};")
    else:
        lines += [f"    wire split_err_{node} = 1'b0;", f"    wire [7:0] split_err_code_{node} = 8'd0;", f"    wire split_close_{node} = 1'b0;"]
    last = f"chain{len(stages) - 1}_out" if stages else "filt_out"
    broadcast = f"""    dau_stream_broadcast #(
        .NUM_OUTPUTS({len(split.segment.branches)})
    ) split_{node} (
        .clk({clk}),
        .rst(lane_rst),
        .input_valid({last}_valid_{tag}),
        .input_ready({last}_ready_{tag}),
        .input_data({last}_data_{tag}),
        .input_last({last}_last_{tag}),
        .output_valid(split_valid_{node}),
        .output_ready(split_ready_{node}),
        .output_data(split_data_{node}),
        .output_last(split_last_{node})
    );"""
    return f"""{front}
{_chain_sv(stages, tag, clk=clk, instance="trunk")}{chr(10).join(lines)}
{broadcast}"""


def _fanout_sv(composition: ScanComposition, *, clk: str, stream_prefix: str = "scan") -> tuple[str, str]:
    """The scan fan-out: wire declarations and the instance — the shared
    partitioner when the composition carries one, the stream broadcast
    otherwise. ``stream_prefix`` names the row stream driving the fan-out
    input (``scan`` from the burst reader by default, ``feed`` from the
    front unpacker, or ``geared`` from the front gearbox)."""
    num_lanes = len(composition.lanes)
    if composition.partitioner is not None:
        wire_decls = f"""    wire [{num_lanes - 1}:0] part_out_valid;
    wire [{num_lanes - 1}:0] part_out_ready;
    wire [{num_lanes * 64 - 1}:0] part_out_data;
    wire [{num_lanes - 1}:0] part_out_last;
    wire [{num_lanes - 1}:0] part_status_valid;
    wire [{num_lanes - 1}:0] part_status_ready;
    wire [{num_lanes - 1}:0] part_status_error;
    wire [{num_lanes * 8 - 1}:0] part_status_error_code;"""
        if "NUM_PARTITIONS" in composition.partitioner.params:
            raise ScanCompositionError("the shared partitioner's NUM_PARTITIONS is derived from the lane count; do not override it via params")
        derived_params = dict(composition.partitioner.params)
        if composition.front_gearbox is not None:
            # whole-record framing, derived from the composition's record size
            record_words = composition.input_row_bytes // 8
            derived_params.update({"RECORD_WORDS": record_words, "RECORD_INPUT": 1, "IN_WIDTH": record_words * 64})
        partitioner_extra_params = "".join(f",\n        .{name}({value})" for name, value in sorted(derived_params.items()))
        instance = f"""    {composition.partitioner.module} #(
        .NUM_PARTITIONS({num_lanes}){partitioner_extra_params}
    ) partitioner (
        .clk({clk}),
        .rst(lane_rst),
{_core_config_binds_sv(composition.partitioner)}        .input_valid({stream_prefix}_valid),
        .input_ready({stream_prefix}_ready),
        .input_data({stream_prefix}_data),
        .input_last({stream_prefix}_last),
        .output_valid(part_out_valid),
        .output_ready(part_out_ready),
        .output_data(part_out_data),
        .output_last(part_out_last),
        .status_valid(part_status_valid),
        .status_ready(part_status_ready),
        .status_error(part_status_error),
        .status_error_code(part_status_error_code)
    );"""
        return wire_decls, instance
    # several wide lanes share the whole beat; the row stream is 64-bit
    beat_width = _wide_lane_source(composition)[0] if composition.wide_lane else 64
    width_param = f",\n        .DATA_WIDTH({beat_width})" if composition.wide_lane else ""
    wire_decls = f"""    wire [{num_lanes - 1}:0] bcast_valid;
    wire [{num_lanes - 1}:0] bcast_ready;
    wire [{beat_width - 1}:0] bcast_data;
    wire bcast_last;"""
    instance = f"""    dau_stream_broadcast #(
        .NUM_OUTPUTS({num_lanes}){width_param}
    ) broadcast (
        .clk({clk}),
        .rst(lane_rst),
        .input_valid({stream_prefix}_valid),
        .input_ready({stream_prefix}_ready),
        .input_data({stream_prefix}_data),
        .input_last({stream_prefix}_last),
        .output_valid(bcast_valid),
        .output_ready(bcast_ready),
        .output_data(bcast_data),
        .output_last(bcast_last)
    );"""
    return wire_decls, instance


def _front_stream_width(composition: ScanComposition) -> int:
    """The feed stream's bit width: the front unpacker's ``OUT_WIDTH``
    module parameter (the rows/cycle axis — 64 emits two beats per quad row,
    128 one whole row per beat), defaulting to the classic 64-bit framing
    when the parameter is not overridden."""
    if composition.front_unpack is None:
        return 64
    return composition.front_unpack.params.get("OUT_WIDTH", 64)


def _uses_load_phase(composition: ScanComposition) -> bool:
    """Whether any core binds a config port to the reserved ``load_phase``
    symbol — the two-phase load: the top then declares the LOAD_PHASE
    register that drives those bindings."""
    cores: list[CoreInstance] = []
    if composition.partitioner is not None:
        cores.append(composition.partitioner)
    if composition.front_unpack is not None:
        cores.append(composition.front_unpack)
    if composition.front_gearbox is not None:
        cores.append(composition.front_gearbox)
    for lane in composition.lanes:
        cores.extend(_tree_cores(lane))
    return any(value == "load_phase" for core in cores for value in core.config.values())


def handle_table_index_width(capacity: int) -> int:
    """Bits needed to index ``capacity`` handle slots, minimum one — a
    one-entry table still needs a one-bit index, and a zero-width part select
    is not representable."""
    return max(1, (capacity - 1).bit_length())


_DEFAULT_HANDLE_TABLE_GENERATED_BY = "dau_build.scan_composition.generate_shell_handle_table_v"


def generate_shell_handle_table_v(*, capacity: int, addr_width: int = 32, generated_by: str = _DEFAULT_HANDLE_TABLE_GENERATED_BY) -> str:
    """The shell's handle table as a standalone plain-Verilog module.

    ``capacity`` generation-checked identities, each naming a granted
    ``[base, base + length)`` region of a shared storage tier. The host
    allocator programs entries; a job names a handle instead of an address,
    and the table answers with the base or with a fault.

    STORAGE IS FLOPS, NOT BRAM, and deliberately. An entry is base + length +
    generation + a live bit -- about ``addr_width + 65`` bits -- and the
    useful capacities are single digits to low tens, so a whole table is a
    few hundred flops. One BRAM36 is spent whole however little of it is
    used, and its output register would put a second cycle in a path that
    already resolves in one. The resolve read IS registered, so the port list
    maps onto a block RAM unchanged if a capacity ever earns one; that is the
    only thing that would have to change.
    """
    if not 0 < capacity <= MAX_HANDLE_TABLE_CAPACITY:
        raise ScanCompositionError(f"handle table capacity must be between 1 and {MAX_HANDLE_TABLE_CAPACITY}, got {capacity}")
    if addr_width < 32:
        raise ScanCompositionError(f"handle table addr_width must be at least 32, got {addr_width}")
    index_width = handle_table_index_width(capacity)
    return f"""// GENERATED by {generated_by} — do not edit.
// The shell handle table: {capacity} generation-checked identities over the
// platform's shared storage tier. A resident dataset addressed by a RAW
// address is a silent wrong answer waiting for a free/reallocate -- the old
// address still reads, it just reads somebody else's bytes now. A handle
// cannot: the generation moves with the allocation, so the region that used
// to answer to it faults instead.
//
// The host allocator writes this table over the register aperture, and it is
// the SAME table a future allocator core would write -- that seam is why the
// programming port is a port and not a register decode.
module dau_shell_handle_table #(
    parameter integer CAPACITY = {capacity},
    parameter integer INDEX_WIDTH = {index_width},
    parameter integer ADDR_WIDTH = {addr_width}
) (
    input wire clk,
    input wire rst,

    // programming port: one slot per write, install or free
    input wire program_install,
    input wire program_free,
    input wire [31:0] program_index,
    input wire [ADDR_WIDTH-1:0] program_base,
    input wire [31:0] program_length,
    input wire [31:0] program_generation,

    // resolve port: one request per job start, answered the following cycle
    input wire resolve_request,
    input wire [31:0] resolve_id,
    input wire [31:0] resolve_generation,
    input wire [31:0] resolve_length,
    output reg resolve_done,
    output reg resolve_fault,
    output reg [7:0] resolve_fault_code,
    output reg [ADDR_WIDTH-1:0] resolve_base
);
    // an integer parameter is SIGNED; comparing a 32-bit id against it
    // directly makes the comparison's signedness depend on the operands, so
    // the limit is carried as an explicit unsigned vector instead
    localparam [31:0] ID_LIMIT = CAPACITY;
    localparam [7:0] FAULT_BAD_ID = 8'h{HANDLE_FAULT_BAD_ID:02X};
    localparam [7:0] FAULT_STALE = 8'h{HANDLE_FAULT_STALE:02X};
    localparam [7:0] FAULT_OUT_OF_BOUNDS = 8'h{HANDLE_FAULT_OUT_OF_BOUNDS:02X};

    reg entry_live [0:CAPACITY-1];
    reg [ADDR_WIDTH-1:0] entry_base [0:CAPACITY-1];
    reg [31:0] entry_length [0:CAPACITY-1];
    reg [31:0] entry_generation [0:CAPACITY-1];
    integer slot;

    wire program_in_range = program_index < ID_LIMIT;
    wire resolve_in_range = resolve_id < ID_LIMIT;
    // MASKED, never raw. At a capacity that is not a power of two an
    // out-of-range id still fits INDEX_WIDTH and would index past the array;
    // the range check rejects the request either way, but the mask is what
    // keeps the array read itself in bounds instead of propagating x through
    // the resolved base.
    wire [INDEX_WIDTH-1:0] program_slot = program_in_range ? program_index[INDEX_WIDTH-1:0] : {{INDEX_WIDTH{{1'b0}}}};
    wire [INDEX_WIDTH-1:0] resolve_slot = resolve_in_range ? resolve_id[INDEX_WIDTH-1:0] : {{INDEX_WIDTH{{1'b0}}}};

    // ONLY the live bits reset. base/length/generation mean nothing until
    // their slot is live, and resetting them would force the arrays into
    // flops where the synthesizer would otherwise infer distributed RAM --
    // the live bit is the one piece of state a refusal depends on.
    always @(posedge clk) begin
        if (rst) begin
            for (slot = 0; slot < CAPACITY; slot = slot + 1) begin
                entry_live[slot] <= 1'b0;
            end
        end else if (program_in_range) begin
            // FREE OUTRANKS INSTALL. The pair arrives as separate register
            // writes so a host cannot raise both, but leaving the collision
            // undefined is exactly how a table starts answering a freed
            // handle again.
            if (program_free) begin
                entry_live[program_slot] <= 1'b0;
            end else if (program_install) begin
                entry_live[program_slot] <= 1'b1;
                entry_base[program_slot] <= program_base;
                entry_length[program_slot] <= program_length;
                entry_generation[program_slot] <= program_generation;
            end
        end
    end

    always @(posedge clk) begin
        if (rst) begin
            resolve_done <= 1'b0;
            resolve_fault <= 1'b0;
            resolve_fault_code <= 8'd0;
            resolve_base <= {{ADDR_WIDTH{{1'b0}}}};
        end else begin
            resolve_done <= resolve_request;
            resolve_base <= entry_base[resolve_slot];
            if (!resolve_in_range) begin
                resolve_fault <= 1'b1;
                resolve_fault_code <= FAULT_BAD_ID;
            end else if (!entry_live[resolve_slot]) begin
                // freed, or never allocated. The generation alone cannot say
                // so, which is why the allocator's liveness is mirrored here
                // rather than inferred from a counter.
                resolve_fault <= 1'b1;
                resolve_fault_code <= FAULT_STALE;
            end else if (entry_generation[resolve_slot] != resolve_generation) begin
                // THE POINT OF THE TABLE. The slot was freed and handed out
                // again, so this caller is naming an allocation that no
                // longer exists -- and the bytes at that base are somebody
                // else's.
                resolve_fault <= 1'b1;
                resolve_fault_code <= FAULT_STALE;
            end else if (resolve_length > entry_length[resolve_slot]) begin
                resolve_fault <= 1'b1;
                resolve_fault_code <= FAULT_OUT_OF_BOUNDS;
            end else begin
                resolve_fault <= 1'b0;
                resolve_fault_code <= 8'd0;
            end
        end
    end
endmodule
"""


def _handle_table_state_decls_sv(composition: ScanComposition, *, addr_width: int) -> str:
    """The top's handle-table state: the programming registers the host
    writes, the table's resolve outputs, and the per-job resolution result.
    Empty for a composition with no table, so that emission stays
    byte-identical."""
    if not composition.handle_table_capacity:
        return ""
    return f"""    reg [31:0] handle_index;
    reg [{addr_width - 1}:0] handle_base;
    reg [31:0] handle_length;
    reg [31:0] handle_generation;
    reg handle_install;
    reg handle_free;
    reg [31:0] job_handle_id;
    reg [31:0] job_handle_generation;
    wire handle_resolve_done;
    wire handle_resolve_fault;
    wire [7:0] handle_resolve_fault_code;
    wire [{addr_width - 1}:0] handle_resolve_base;
    reg handle_pending;
    reg handle_fail;
    reg [7:0] handle_fail_code;
    reg handle_go;
    reg [{addr_width - 1}:0] handle_resolved_base;
"""


def _handle_table_sim_state_decls_sv(addr_width: int) -> str:
    """The sim harness's share of the handle-table state: the resolve outputs
    and the per-job result. The programming registers are PORTS there — the
    harness has no register aperture to write them from — so only the state
    the resolution itself owns is declared."""
    return f"""    wire handle_resolve_done;
    wire handle_resolve_fault;
    wire [7:0] handle_resolve_fault_code;
    wire [{addr_width - 1}:0] handle_resolve_base;
    reg handle_pending;
    reg handle_fail;
    reg [7:0] handle_fail_code;
    reg handle_go;
    reg [{addr_width - 1}:0] handle_resolved_base;

"""


def _handle_table_block_sv(composition: ScanComposition, *, addr_width: int, clk: str, rst: str, start: str) -> str:
    """The handle table instance and the job-start resolution handshake.

    The resolve costs one cycle, which is why ``handle_go`` exists: the units
    start on the cycle the table answers, not on the cycle the host wrote
    JOB_CONTROL. A fault latches into ``handle_fail`` and the units never
    start at all — refusing is the whole point, so a refused job must not read
    a single beat from the address the stale handle used to name."""
    if not composition.handle_table_capacity:
        return ""
    return f"""    dau_shell_handle_table #(
        .CAPACITY({composition.handle_table_capacity}),
        .INDEX_WIDTH({handle_table_index_width(composition.handle_table_capacity)}),
        .ADDR_WIDTH({addr_width})
    ) handle_table (
        .clk({clk}),
        .rst({rst}),
        .program_install(handle_install),
        .program_free(handle_free),
        .program_index(handle_index),
        .program_base(handle_base),
        .program_length(handle_length),
        .program_generation(handle_generation),
        // an off-grid length already fails as 0xFE, so it never reaches the
        // table: one job, one refusal reason, decided in one place
        .resolve_request({start} && length_ok),
        .resolve_id(job_handle_id),
        .resolve_generation(job_handle_generation),
        .resolve_length(input_length_bytes),
        .resolve_done(handle_resolve_done),
        .resolve_fault(handle_resolve_fault),
        .resolve_fault_code(handle_resolve_fault_code),
        .resolve_base(handle_resolve_base)
    );

    always @(posedge {clk}) begin
        if ({rst}) begin
            handle_pending <= 1'b0;
            handle_fail <= 1'b0;
            handle_fail_code <= 8'd0;
            handle_go <= 1'b0;
            handle_resolved_base <= {addr_width}'d0;
        end else begin
            handle_go <= 1'b0;
            if ({start}) begin
                handle_pending <= length_ok;
                handle_fail <= 1'b0;
                handle_fail_code <= 8'd0;
            end else if (handle_pending && handle_resolve_done) begin
                handle_pending <= 1'b0;
                handle_fail <= handle_resolve_fault;
                handle_fail_code <= handle_resolve_fault_code;
                handle_resolved_base <= handle_resolve_base;
                handle_go <= !handle_resolve_fault;
            end
        end
    end

"""


def _handle_table_error_branch_sv(composition: ScanComposition, *, error: str, error_code: str) -> str:
    """The refused-handle branch of the job error mux, ranked directly below
    the length gate: both are pre-start refusals, and neither can coincide
    with a reader or writer error because the units never ran."""
    if not composition.handle_table_capacity:
        return ""
    return f""" else if (handle_fail) begin
            {error} = 1'b1;
            {error_code} = handle_fail_code;
        end"""


def _front_unpack_wire_decls_sv(composition: ScanComposition) -> str:
    """The front unpacker's widened row stream (``feed_*``, driving the
    fan-out input at the composed ``OUT_WIDTH``), its status bundle, and the
    sticky error latch. Empty string when the composition carries no front
    unpacker, so the block stays byte-identical."""
    if composition.front_unpack is None:
        return ""
    return f"""    wire feed_valid;
    wire feed_ready;
    wire [{_front_stream_width(composition) - 1}:0] feed_data;
    wire feed_last;
    wire front_unpack_status_valid;
    wire front_unpack_status_ready;
    wire front_unpack_status_error;
    wire [7:0] front_unpack_status_error_code;
    reg front_unpack_error;
    reg [7:0] front_unpack_error_code;
"""


def _front_unpack_instance_sv(composition: ScanComposition, *, clk: str) -> str:
    """The front unpacker instance: the burst reader's row stream
    (``scan_*``) in, the widened row stream (``feed_*``) out to the fan-out,
    its config the four field descriptors + ``cfg_bypass``. Its status is a
    front-stage close-out (silent on success, ERR_CONFIG/ERR_STREAM only):
    consumed here (``status_ready`` tied high) and latched into the sticky
    ``front_unpack_error`` reg for the job error mux. Unlike the reader — which
    flushes the batch's ``last`` even on a read error, so the lanes still
    close out — the unpacker withholds ``last`` on a bad-config / torn-row
    batch, so that batch never completes the lane writers (they re-arm only
    from ``UNIT_IDLE`` and reset only on the peripheral ``aresetn``). The
    error is therefore a fatal job abort: it is held for the LAST_ERROR
    readback until the host issues a peripheral reset. A well-formed feed
    (valid config, whole rows) never raises it. Empty string when the
    composition carries no front unpacker, so the emission stays
    byte-identical."""
    core = composition.front_unpack
    if core is None:
        return ""
    return f"""    {core.module}{_core_param_override_sv(core)} front_unpack (
        .clk({clk}),
        .rst(lane_rst),
{_core_config_binds_sv(core, "front_unpack")}        .input_valid(scan_valid),
        .input_ready(scan_ready),
        .input_data(scan_data),
        .input_last(scan_last),
        .output_valid(feed_valid),
        .output_ready(feed_ready),
        .output_data(feed_data),
        .output_last(feed_last),
        .status_valid(front_unpack_status_valid),
        .status_ready(front_unpack_status_ready),
        .status_error(front_unpack_status_error),
        .status_error_code(front_unpack_status_error_code)
    );

    assign front_unpack_status_ready = 1'b1;

"""


def _front_unpack_error_branch_sv(composition: ScanComposition, *, error: str, error_code: str) -> str:
    """The first-error-wins branch that surfaces the latched front-unpack
    error into the job error mux, wedged between the reader's branch and the
    lane writers'. Reads the sticky ``front_unpack_error`` reg (the close-out
    is a one-cycle pulse), so LAST_ERROR holds the code until the host resets.
    Empty string when the composition carries no front unpacker, so the mux
    stays byte-identical."""
    if composition.front_unpack is None:
        return ""
    return f"""            end else if (front_unpack_error) begin
                {error} = 1'b1;
                {error_code} = front_unpack_error_code;
"""


def _front_unpack_error_reset_sv(composition: ScanComposition) -> str:
    """Reset fragment (12-space indent) clearing the latched front-unpack
    error. Empty string when no front unpacker."""
    if composition.front_unpack is None:
        return ""
    return "            front_unpack_error <= 1'b0;\n            front_unpack_error_code <= 8'd0;\n"


def _front_unpack_error_latch_sv(composition: ScanComposition) -> str:
    """Latch fragment (12-space indent): a front-unpack close-out error is
    sampled sticky (``status_ready`` is tied high, so the close-out is one
    cycle) and held until a peripheral reset. A torn/bad-config feed hangs the
    lane writers (no ``last`` arrives) and they recover only on reset, so the
    error must NOT be cleared on job start. Empty string when no front
    unpacker."""
    if composition.front_unpack is None:
        return ""
    return (
        "            if (front_unpack_status_valid && front_unpack_status_error) begin\n"
        "                front_unpack_error <= 1'b1;\n"
        "                front_unpack_error_code <= front_unpack_status_error_code;\n"
        "            end\n"
    )


def _front_gearbox_wire_decls_sv(composition: ScanComposition) -> str:
    """Whole-record stream, status bundle, and sticky gearbox error."""
    if composition.front_gearbox is None:
        return ""
    return f"""    wire geared_valid;
    wire geared_ready;
    wire [{composition.input_row_bytes * 8 - 1}:0] geared_data;
    wire geared_last;
    wire front_gearbox_status_valid;
    wire front_gearbox_status_ready;
    wire front_gearbox_status_error;
    wire [7:0] front_gearbox_status_error_code;
    reg front_gearbox_error;
    reg [7:0] front_gearbox_error_code;
"""


def _front_gearbox_instance_sv(composition: ScanComposition, *, clk: str) -> str:
    """Wide reader stream in, one whole record per beat out to dispatcher."""
    core = composition.front_gearbox
    if core is None:
        return ""
    extra_params = "".join(f",\n        .{name}({value})" for name, value in core.params.items())
    return f"""    {core.module} #(
        .IN_WIDTH({composition.data_width}),
        .RECORD_WORDS({composition.input_row_bytes // 8}){extra_params}
    ) front_gearbox (
        .clk({clk}),
        .rst(lane_rst),
        .cfg_input_records(input_length_bytes / 32'd{composition.input_row_bytes}),
{_core_config_binds_sv(core)}        .input_valid(scan_valid),
        .input_ready(scan_ready),
        .input_data(scan_data),
        .input_last(scan_last),
        .output_valid(geared_valid),
        .output_ready(geared_ready),
        .output_data(geared_data),
        .output_last(geared_last),
        .status_valid(front_gearbox_status_valid),
        .status_ready(front_gearbox_status_ready),
        .status_error(front_gearbox_status_error),
        .status_error_code(front_gearbox_status_error_code)
    );

    assign front_gearbox_status_ready = 1'b1;

"""


def _front_gearbox_error_branch_sv(composition: ScanComposition, *, error: str, error_code: str) -> str:
    """Surface the sticky gearbox error after reader errors."""
    if composition.front_gearbox is None:
        return ""
    return f"""            end else if (front_gearbox_error) begin
                {error} = 1'b1;
                {error_code} = front_gearbox_error_code;
"""


def _front_gearbox_error_reset_sv(composition: ScanComposition) -> str:
    """Reset fragment clearing the sticky gearbox error."""
    if composition.front_gearbox is None:
        return ""
    return "            front_gearbox_error <= 1'b0;\n            front_gearbox_error_code <= 8'd0;\n"


def _front_gearbox_error_latch_sv(composition: ScanComposition) -> str:
    """Latch gearbox close-out errors until peripheral reset."""
    if composition.front_gearbox is None:
        return ""
    return (
        "            if (front_gearbox_status_valid && front_gearbox_status_error) begin\n"
        "                front_gearbox_error <= 1'b1;\n"
        "                front_gearbox_error_code <= front_gearbox_status_error_code;\n"
        "            end\n"
    )


def _writer_error_priority_sv(composition: ScanComposition, *, error: str, error_code: str) -> str:
    """First-error-wins fall-through over the lane writers (the reader's
    branch comes first at the call site). A disabled lane's writer did not
    run this job, so what it holds is an earlier job's and is left out."""
    return "\n".join(
        f"""            end else if (writer_error_{i}{f" && {_lane_on(composition, i)}" if composition.lane_enable else ""}) begin
                {error} = 1'b1;
                {error_code} = writer_error_code_{i};"""
        for i in range(len(_windows(composition)))
    )


def _validate_against_sources(composition: ScanComposition, sources: Sequence[Path | str]) -> None:
    """Slang-parse every core of the composition out of ``sources`` and
    check it against the stream+status contract (``validate_stream_core``,
    with the lane core's ``count_port``; partition filters and the shared
    partitioner carry none) and its config-binding names (every config key
    must be an input port of the parsed module). Raises
    ``ScanCompositionError`` listing every violation."""
    from dau_build.sv_contract import StreamContractError, module_ports, validate_stream_core

    cores: list[tuple[CoreInstance, str | None]] = []
    if composition.front_unpack is not None:
        cores.append((composition.front_unpack, None))
    if composition.front_gearbox is not None:
        cores.append((composition.front_gearbox, None))
    if composition.partitioner is not None:
        cores.append((composition.partitioner, None))
    splits, windows = _tree(composition)
    for split in splits:
        cores.extend((core, None) for core in split.segment.cores)
    for window in windows:
        lane = window.segment
        if lane.partition is not None:
            cores.append((lane.partition, None))
        for stage in lane.chain:
            cores.append((stage, None))
        cores.append((lane.sink, lane.count_port))

    violations: list[str] = []
    for core, count_port in cores:
        try:
            ports = module_ports(sources, core.module)
        except StreamContractError as exc:
            violations.append(f"{core.module}: {exc}")
            continue
        violations.extend(f"{core.module}: {violation}" for violation in validate_stream_core(sources, core.module, count_port=count_port))
        for key in core.config:
            if ports.get(key) != "input":
                available = ", ".join(sorted(name for name, direction in ports.items() if direction == "input" and name.startswith("cfg_"))) or "none"
                violations.append(f"{core.module}: config binding {key!r} is not an input port (cfg ports: {available})")
    if violations:
        raise ScanCompositionError(
            f"composition {composition.name!r} fails interface validation:\n" + "\n".join(f"  - {violation}" for violation in violations)
        )


def generate_scan_composition_top_sv(
    composition: ScanComposition,
    *,
    sources: Sequence[Path | str] | None = None,
    generated_by: str = _DEFAULT_GENERATED_BY,
    platform_id: str,
) -> str:
    """Walk a ``ScanComposition``: one AXI burst reader scans the input
    window once and fans the row stream to the composition's lanes — each
    an optional partition filter feeding an operator core in the binding
    the composition carries, and a record writer with its own
    OUTPUT_ADDRESS register (the lane register block). The lane writers
    share the M_AXI write channels through the write mux; the reader owns
    the read channels.

    When ``sources`` is given, every core's slang-parsed interface is
    validated before anything is emitted (contract conformance plus every
    config-binding key checked against the module's real input ports);
    without sources the walker emits from data alone. ``generated_by``
    names the generator in the output banner."""
    _validate_composition_shape(composition)  # model_copy skips model_post_init
    if sources is not None:
        _validate_against_sources(composition, sources)
    # the on-wire platform identity word, encoded little-endian into a single
    # 32-bit PLATFORM_ID parameter (inline so this public generator stays free
    # of the private core's encoder)
    platform_id_bytes = platform_id.encode("ascii")
    if not 1 <= len(platform_id_bytes) <= 4:
        raise ValueError(f"platform_id must be 1 to 4 ASCII bytes, got {platform_id!r}")
    platform_id_u32 = int.from_bytes(platform_id_bytes.ljust(4, b"\x00"), "little")
    regs = composition.registers
    addr_width = composition.addr_width
    burst_beats = composition.burst_beats
    data_width = composition.data_width
    # single shared M_AXI at 64-bit; a split wide read (M_AXI_R) + narrow
    # write (M_AXI_W) at wider tiers — the reader and write mux bind the top
    # signals through these prefixes (both "m_axi_" at 64, byte-identical)
    read_bus = "m_axi_" if data_width == 64 else "m_axi_r_"
    write_bus = "m_axi_" if data_width == 64 else "m_axi_w_"
    # emit the reader DATA_WIDTH param only when widened, so the 64-bit top
    # stays byte-identical to the pre-width goldens (the RTL default is 64)
    reader_data_width_param = "" if data_width == 64 else f"        .DATA_WIDTH({data_width}),\n"
    # the S_AXI clock associates with the memory master(s): the shared M_AXI at
    # 64, or the split M_AXI_R + M_AXI_W when widened
    associated_busif = "S_AXI:M_AXI" if data_width == 64 else "S_AXI:M_AXI_R:M_AXI_W"
    module_name = composition.module_name
    # a lane register block and a record writer per sink: one per lane
    # unless a lane branches
    num_lanes = len(_windows(composition))
    lanes = range(num_lanes)
    lane_localparams = "\n".join(
        f"    localparam [11:0] ADDR_LANE{i}_OUTPUT_ADDRESS = 12'h{regs.lane_register(i, regs.lane_output_address_low):03X};\n"
        f"    localparam [11:0] ADDR_LANE{i}_RESULT_LENGTH = 12'h{regs.lane_register(i, regs.lane_result_length_low):03X};\n"
        f"    localparam [11:0] ADDR_LANE{i}_RECORD_COUNT_LOW = 12'h{regs.lane_register(i, regs.lane_record_count_low):03X};\n"
        f"    localparam [11:0] ADDR_LANE{i}_RECORD_COUNT_HIGH = 12'h{regs.lane_register(i, regs.lane_record_count_high):03X};\n"
        f"    localparam [11:0] ADDR_LANE{i}_ERROR = 12'h{regs.lane_register(i, regs.lane_error):03X};"
        + (
            f"\n    localparam [11:0] ADDR_LANE{i}_OUTPUT_ADDRESS_HIGH = 12'h{regs.lane_register(i, regs.lane_output_address_high):03X};"
            if addr_width > 32
            else ""
        )
        for i in lanes
    )
    uses_load_phase = _uses_load_phase(composition)
    handle_table = composition.handle_table_capacity > 0
    lane_reg_decls = "\n".join(f"    reg [{addr_width - 1}:0] lane_output_address_{i};" for i in lanes)
    load_phase_decl = "    reg load_phase;\n" if uses_load_phase else ""
    lane_wire_decls = _lane_wire_decls_sv(composition)
    lane_flat_assigns = _lane_flat_assigns_sv(composition)
    lane_instances = _lane_units_sv(composition, clk="s_axi_aclk", writer_rst="!s_axi_aresetn")
    stream_prefix = "scan"
    if composition.front_unpack is not None:
        stream_prefix = "feed"
    elif composition.front_gearbox is not None:
        stream_prefix = "geared"
    fanout_wire_decls, fanout_instance = (
        ("", "") if _wide_direct(composition) else _fanout_sv(composition, clk="s_axi_aclk", stream_prefix=stream_prefix)
    )
    front_unpack_wire_decls = _front_unpack_wire_decls_sv(composition)
    front_unpack_instance = _front_unpack_instance_sv(composition, clk="s_axi_aclk")
    front_gearbox_wire_decls = _front_gearbox_wire_decls_sv(composition)
    front_gearbox_instance = _front_gearbox_instance_sv(composition, clk="s_axi_aclk")
    front_stage_error_branch = _front_unpack_error_branch_sv(
        composition, error="job_error", error_code="job_error_code"
    ) + _front_gearbox_error_branch_sv(composition, error="job_error", error_code="job_error_code")
    front_stage_error_reset = _front_unpack_error_reset_sv(composition) + _front_gearbox_error_reset_sv(composition)
    front_stage_error_latch = _front_unpack_error_latch_sv(composition) + _front_gearbox_error_latch_sv(composition)
    length_align_bits = _length_align_bits(composition)
    grid_bytes = 1 << length_align_bits
    length_ok_check = f"input_length_bytes[{length_align_bits - 1}:0] == {length_align_bits}'d0"

    # a disabled lane's writer is never started, so it is not waited for
    all_writers_done = " && ".join(f"(writer_done_{i} || !lane_enable[{i}])" if composition.lane_enable else f"writer_done_{i}" for i in lanes)
    any_writer_busy = " || ".join(f"writer_busy_{i}" for i in lanes)
    error_priority = _writer_error_priority_sv(composition, error="job_error", error_code="job_error_code")
    handle_table_decls = _handle_table_state_decls_sv(composition, addr_width=addr_width)
    handle_table_block = _handle_table_block_sv(composition, addr_width=addr_width, clk="s_axi_aclk", rst="!s_axi_aresetn", start="job_start")
    handle_error_branch = _handle_table_error_branch_sv(composition, error="job_error", error_code="job_error_code")
    handle_table_module = (
        f"\n{generate_shell_handle_table_v(capacity=composition.handle_table_capacity, addr_width=addr_width)}" if handle_table else ""
    )
    # With a table the units start when the RESOLVE answers, not when the host
    # writes JOB_CONTROL, and the reader's address is the resolved base rather
    # than a register the host set. Everything else about the job is unchanged;
    # a table-less composition emits every one of these byte-identically.
    unit_start_expr = "handle_go" if handle_table else "job_start && length_ok"
    reader_address = "handle_resolved_base" if handle_table else "input_address"
    # a resolve in flight is the job being busy — otherwise the one cycle
    # between JOB_CONTROL and the answer reads back as idle-and-done
    handle_busy_term = "handle_pending || " if handle_table else ""
    handle_done_term = "handle_fail || " if handle_table else ""
    handle_done_gate = "!handle_pending && " if handle_table else ""
    # the register survives so the map does not shift under a host that decodes
    # it, but it drives nothing: naming a raw address is the thing the table
    # exists to take away, so leaving it wired would leave the hole open.
    input_address_note = (
        "    // INPUT_ADDRESS is retained for register-map stability and feeds\n    // NOTHING: the job's address is the resolved handle base.\n"
        if handle_table
        else ""
    )

    def lane_high_read(i: int) -> str:
        if addr_width <= 32:
            return ""
        return f"\n                    ADDR_LANE{i}_OUTPUT_ADDRESS_HIGH: s_axi_rdata <= lane_output_address_{i}[{addr_width - 1}:32];"

    # the lane write address takes the same low/high treatment as the job read
    # address: a bare 32-bit write into a wider register leaves the top bits
    # unreachable, so a lane could only ever write below 4 GiB
    if addr_width > 32:
        write_case_items = "\n".join(
            f"                    ADDR_LANE{i}_OUTPUT_ADDRESS: lane_output_address_{i}[31:0] <= write_data;\n"
            f"                    ADDR_LANE{i}_OUTPUT_ADDRESS_HIGH: lane_output_address_{i}[{addr_width - 1}:32] <= write_data[{addr_width - 33}:0];"
            for i in lanes
        )
    else:
        write_case_items = "\n".join(f"                    ADDR_LANE{i}_OUTPUT_ADDRESS: lane_output_address_{i} <= write_data;" for i in lanes)
    read_case_items = "\n".join(
        f"""                    ADDR_LANE{i}_OUTPUT_ADDRESS: s_axi_rdata <= lane_output_address_{i}[31:0];
                    ADDR_LANE{i}_RESULT_LENGTH: s_axi_rdata <= lane_result_length_{i};
                    ADDR_LANE{i}_RECORD_COUNT_LOW: s_axi_rdata <= lane_bar_count_{i}[31:0];
                    ADDR_LANE{i}_RECORD_COUNT_HIGH: s_axi_rdata <= lane_bar_count_{i}[63:32];
                    ADDR_LANE{i}_ERROR: s_axi_rdata <= {{24'd0, writer_error_code_{i}}};{lane_high_read(i)}"""
        for i in lanes
    )
    lane_reset_items = "\n".join(f"            lane_output_address_{i} <= {addr_width}'d0;" for i in lanes)
    lane_count_clear_items = "\n".join(f"                lane_bar_count_{i} <= 64'd0;" for i in lanes)
    lane_count_latch_items = "\n".join(
        f"""            if (sink_status_valid_{i} && sink_status_ready_{i}) begin
                lane_bar_count_{i} <= sink_bar_count_{i};
            end"""
        for i in lanes
    )
    wide_address = addr_width > 32
    input_address_low_write = (
        "                    ADDR_INPUT_ADDRESS_LOW: input_address[31:0] <= write_data;\n"
        if wide_address
        else f"                    ADDR_INPUT_ADDRESS_LOW: input_address <= write_data[{addr_width - 1}:0];\n"
    )
    input_address_high_write = (
        f"                    ADDR_INPUT_ADDRESS_HIGH: input_address[{addr_width - 1}:32] <= write_data[{addr_width - 33}:0];\n"
        if wide_address
        else ""
    )
    # a narrower-than-32 slice zero-extends on assignment to the 32-bit read
    # data, so no concatenation is needed (and a 64-bit master's high half is
    # exactly 32 bits, where a pad would be zero-width and illegal)
    input_address_high_read = (
        f"\n                    ADDR_INPUT_ADDRESS_HIGH: s_axi_rdata <= input_address[{addr_width - 1}:32];" if wide_address else ""
    )
    register_names: tuple[tuple[str, int], ...] = (
        ("LAST_ERROR", regs.last_error),
        ("JOB_CONTROL", regs.job_control),
        ("JOB_STATUS", regs.job_status),
        ("INPUT_ADDRESS_LOW", regs.input_address_low),
        ("INPUT_LENGTH_LOW", regs.input_length_low),
    )
    if wide_address:
        register_names = register_names + (("INPUT_ADDRESS_HIGH", regs.input_address_high),)
    if uses_load_phase:
        register_names = register_names + (("LOAD_PHASE", regs.load_phase),)
    if composition.lane_enable:
        register_names = register_names + (("LANE_ENABLE", regs.lane_enable),)
    if handle_table:
        register_names = register_names + (
            ("HANDLE_INDEX", regs.handle_index),
            ("HANDLE_BASE_LOW", regs.handle_base_low),
            ("HANDLE_LENGTH", regs.handle_length),
            ("HANDLE_GENERATION", regs.handle_generation),
            ("HANDLE_CONTROL", regs.handle_control),
            ("JOB_HANDLE_ID", regs.job_handle_id),
            ("JOB_HANDLE_GENERATION", regs.job_handle_generation),
        )
        if wide_address:
            register_names = register_names + (("HANDLE_BASE_HIGH", regs.handle_base_high),)
    localparams = _register_localparams_sv(register_names)
    load_phase_reset = "            load_phase <= 1'b0;\n" if uses_load_phase else ""
    load_phase_write = "                    ADDR_LOAD_PHASE: load_phase <= write_data[0];\n" if uses_load_phase else ""
    # leading newline so an unused register leaves the read block byte-identical
    load_phase_read = "\n                    ADDR_LOAD_PHASE: s_axi_rdata <= {31'd0, load_phase};" if uses_load_phase else ""
    # the lane enable and the config registers: what a host sets between
    # jobs to say which lanes run and with what settings. Each emits nothing
    # for a composition that declares none.
    if composition.lane_enable:
        lane_enable_decl = f"    reg [{num_lanes - 1}:0] lane_enable;\n"
        lane_enable_reset = f"            lane_enable <= {{{num_lanes}{{1'b1}}}};\n"
        lane_enable_write = f"                    ADDR_LANE_ENABLE: lane_enable <= write_data[{num_lanes - 1}:0];\n"
        lane_enable_read = f"\n                    ADDR_LANE_ENABLE: s_axi_rdata <= {_zero_extended('lane_enable', num_lanes)};"
    else:
        lane_enable_decl = lane_enable_reset = lane_enable_write = lane_enable_read = ""
    config_decls = lane_enable_decl + _config_register_decls_sv(composition)
    config_reset = lane_enable_reset + _config_register_reset_sv(composition)
    config_write = lane_enable_write + _config_register_write_cases_sv(composition)
    config_read = lane_enable_read + _config_register_read_cases_sv(composition)
    # the handle-table aperture. The programming registers stage one entry and
    # the CONTROL write commits it (install or free) — a one-cycle pulse, so a
    # single write can never install twice. JOB_HANDLE_* names the handle the
    # NEXT job resolves; both reset to zero, and generation zero is one the
    # allocator never issues (its generations start at one), so a host that
    # forgets to arm a handle is refused on its first job rather than quietly
    # reading slot zero.
    if handle_table:
        handle_base_write = (
            f"                    ADDR_HANDLE_BASE_LOW: handle_base[31:0] <= write_data;\n"
            f"                    ADDR_HANDLE_BASE_HIGH: handle_base[{addr_width - 1}:32] <= write_data[{addr_width - 33}:0];\n"
            if wide_address
            else f"                    ADDR_HANDLE_BASE_LOW: handle_base <= write_data[{addr_width - 1}:0];\n"
        )
        handle_base_read = f"\n                    ADDR_HANDLE_BASE_HIGH: s_axi_rdata <= handle_base[{addr_width - 1}:32];" if wide_address else ""
        handle_reset = f"""            handle_index <= 32'd0;
            handle_base <= {addr_width}'d0;
            handle_length <= 32'd0;
            handle_generation <= 32'd0;
            handle_install <= 1'b0;
            handle_free <= 1'b0;
            job_handle_id <= 32'd0;
            job_handle_generation <= 32'd0;
"""
        handle_tick = """            handle_install <= 1'b0;
            handle_free <= 1'b0;
"""
        handle_write_cases = f"""                    ADDR_HANDLE_INDEX: handle_index <= write_data;
{handle_base_write}                    ADDR_HANDLE_LENGTH: handle_length <= write_data;
                    ADDR_HANDLE_GENERATION: handle_generation <= write_data;
                    ADDR_HANDLE_CONTROL: begin
                        handle_install <= write_data[{HANDLE_CONTROL_INSTALL_BIT}];
                        handle_free <= write_data[{HANDLE_CONTROL_FREE_BIT}];
                    end
                    ADDR_JOB_HANDLE_ID: job_handle_id <= write_data;
                    ADDR_JOB_HANDLE_GENERATION: job_handle_generation <= write_data;
"""
        # CONTROL reads back the resolution state rather than the write bits
        # (which are pulses and would always read zero): a host that sees a
        # refused job can tell a fault from a job that never started.
        handle_read_cases = f"""
                    ADDR_HANDLE_INDEX: s_axi_rdata <= handle_index;
                    ADDR_HANDLE_BASE_LOW: s_axi_rdata <= handle_base[31:0];{handle_base_read}
                    ADDR_HANDLE_LENGTH: s_axi_rdata <= handle_length;
                    ADDR_HANDLE_GENERATION: s_axi_rdata <= handle_generation;
                    ADDR_HANDLE_CONTROL: s_axi_rdata <= {{30'd0, handle_fail, handle_pending}};
                    ADDR_JOB_HANDLE_ID: s_axi_rdata <= job_handle_id;
                    ADDR_JOB_HANDLE_GENERATION: s_axi_rdata <= job_handle_generation;"""
    else:
        handle_reset = handle_tick = handle_write_cases = handle_read_cases = ""
    # THE HIGH HALF OF THE JOB ADDRESS. AXI-Lite carries 32 bits per access,
    # so a job master wider than 32 bits needs a second register or its top
    # bits are unreachable — which is exactly why a build could only ever
    # map the low 4 GiB. Emitted ONLY when the master is actually wider, so
    # a 32-bit design's register block stays byte-identical.
    register_process = _axi_lite_register_process_sv(
        write_default_comment="other job fields accepted and ignored",
        reset_extra=f"""            input_address <= {addr_width}'d0;
            input_length_bytes <= 32'd0;
            job_start <= 1'b0;
            length_fail <= 1'b0;
{load_phase_reset}{config_reset}{handle_reset}{front_stage_error_reset}            prev_done <= 1'b1;
            pipeline_error_reset <= 1'b0;
{lane_reset_items}
{lane_count_clear_items.replace("                ", "            ")}
""",
        tick_extra=f"""{handle_tick}            prev_done <= job_done;
            pipeline_error_reset <= job_done && !prev_done && job_error;
            if (job_start) begin
                length_fail <= !length_ok;
{lane_count_clear_items}
            end
{front_stage_error_latch}{lane_count_latch_items}
""",
        write_cases_extra=f"""{input_address_low_write}{input_address_high_write}                    ADDR_INPUT_LENGTH_LOW: input_length_bytes <= write_data;
{load_phase_write}{config_write}{handle_write_cases}{write_case_items}
""",
        read_cases_extra=f"""                    ADDR_INPUT_ADDRESS_LOW: s_axi_rdata <= input_address[31:0];{input_address_high_read}
                    ADDR_INPUT_LENGTH_LOW: s_axi_rdata <= input_length_bytes;{load_phase_read}{config_read}{handle_read_cases}
                    12'hFC0: s_axi_rdata <= dbg_first_stream_word[31:0];
                    12'hFC4: s_axi_rdata <= dbg_first_stream_word[63:32];
                    12'hFC8: s_axi_rdata <= dbg_first_araddr;
                    12'hFCC: s_axi_rdata <= dbg_beats_while_idle;
                    12'hFD0: s_axi_rdata <= dbg_final_fifo_count;
{read_case_items}
""",
    )

    return f"""`default_nettype none

// GENERATED by {generated_by} — do not
// edit. Scan composition {composition.name}: one scan fanned to {num_lanes}
// lane(s) behind the DAU stream-job register contract with the NoC lane
// register block. Plain-Verilog top (BD module references require it).
module {module_name} #(
    parameter [31:0] PLATFORM_ID = 32'h{platform_id_u32:08X},
    parameter [31:0] OPERATOR_BITMAP = 32'h{composition.operator_bitmap:08X},
    parameter [31:0] LANE_COUNT = 32'd{num_lanes},
    parameter [31:0] HOST_OPCODE_BITMAP = 32'h{composition.host_opcode_bitmap:08X},
    parameter [31:0] SORT_CAPACITY = 32'd{composition.sort_capacity},
    parameter [63:0] BUILD_ID = 64'h{composition.build_id:016X}
) (
    (* X_INTERFACE_INFO = "xilinx.com:signal:clock:1.0 s_axi_aclk CLK" *)
    (* X_INTERFACE_PARAMETER = "ASSOCIATED_BUSIF {associated_busif}, ASSOCIATED_RESET s_axi_aresetn" *)
    input wire s_axi_aclk,
    (* X_INTERFACE_INFO = "xilinx.com:signal:reset:1.0 s_axi_aresetn RST" *)
    (* X_INTERFACE_PARAMETER = "POLARITY ACTIVE_LOW" *)
    input wire s_axi_aresetn,

{_s_axi_lite_ports_sv()}

{_m_axi_ports_sv(addr_width=addr_width, burst_beats=burst_beats, data_width=data_width)}
);
    // window-relative decode (the AXI address carries the BAR offset)
{localparams}
{lane_localparams}

{_axi_lite_decode_wires_sv()}

{input_address_note}    reg [{addr_width - 1}:0] input_address;
    reg [31:0] input_length_bytes;
    reg job_start;
{load_phase_decl}{config_decls}{handle_table_decls}{lane_reg_decls}

    wire reader_busy;
    wire reader_done;
    wire reader_error;
    wire [7:0] reader_error_code;
    wire [63:0] dbg_first_stream_word;
    wire [31:0] dbg_first_araddr;
    wire [31:0] dbg_beats_while_idle;
    wire [31:0] dbg_final_fifo_count;
    wire scan_valid;
    wire scan_ready;
    wire [{data_width - 1}:0] scan_data;
    wire scan_last;
{front_unpack_wire_decls}{front_gearbox_wire_decls}{fanout_wire_decls}
{_wr_flat_decls_sv(composition)}
{lane_wire_decls}

    // the {grid_bytes}-byte row grid is enforced before any unit starts: a rejected
    // length must not leave the writers waiting on a status
    reg length_fail;
    wire length_ok = (input_length_bytes != 32'd0) && ({length_ok_check});
    wire unit_start = {unit_start_expr};

    wire job_busy = reader_busy || {handle_busy_term}{any_writer_busy};
    wire job_done = length_fail || {handle_done_term}({handle_done_gate}reader_done && {all_writers_done});
    reg job_error;
    reg [7:0] job_error_code;
    reg prev_done;
    reg pipeline_error_reset;
    wire lane_rst = !s_axi_aresetn || pipeline_error_reset;

{_axi_lite_decode_assigns_sv()}

    always @(*) begin
        if (length_fail) begin
            job_error = 1'b1;
            job_error_code = 8'hFE;
        end{handle_error_branch} else begin
            if (reader_error) begin
                job_error = 1'b1;
                job_error_code = reader_error_code;
{front_stage_error_branch}{error_priority}
            end else begin
                job_error = 1'b0;
                job_error_code = 8'd0;
            end
        end
    end

{_identity_registers_instance_sv()}

{handle_table_block}    dau_axi_burst_reader #(
        .ADDR_WIDTH({addr_width}),
        .BURST_BEATS({burst_beats}),
{reader_data_width_param}        .LENGTH_ALIGN_BITS({length_align_bits})
    ) reader (
        .clk(s_axi_aclk),
        .rst(!s_axi_aresetn),
        .start(unit_start),
        .read_address({reader_address}),
        .read_length_bytes(input_length_bytes),
        .busy(reader_busy),
        .done(reader_done),
        .error(reader_error),
        .error_code(reader_error_code),
        .m_axi_araddr({read_bus}araddr),
        .m_axi_arlen({read_bus}arlen),
        .m_axi_arsize({read_bus}arsize),
        .m_axi_arburst({read_bus}arburst),
        .m_axi_arvalid({read_bus}arvalid),
        .m_axi_arready({read_bus}arready),
        .m_axi_rdata({read_bus}rdata),
        .m_axi_rresp({read_bus}rresp),
        .m_axi_rlast({read_bus}rlast),
        .m_axi_rvalid({read_bus}rvalid),
        .m_axi_rready({read_bus}rready),
        .stream_valid(scan_valid),
        .stream_ready(scan_ready),
        .stream_data(scan_data),
        .stream_last(scan_last),
        .dbg_first_stream_word(dbg_first_stream_word),
        .dbg_first_araddr(dbg_first_araddr),
        .dbg_beats_while_idle(dbg_beats_while_idle),
        .dbg_final_fifo_count(dbg_final_fifo_count)
    );

{front_unpack_instance}{front_gearbox_instance}{fanout_instance}

{lane_instances}

{lane_flat_assigns}

    dau_axi_write_mux #(
        .NUM_INPUTS({num_lanes}),
        .ADDR_WIDTH({addr_width})
    ) write_mux (
        .clk(s_axi_aclk),
        .rst(!s_axi_aresetn),
        .s_awaddr(wr_awaddr_flat),
        .s_awlen(wr_awlen_flat),
        .s_awvalid(wr_awvalid_flat),
        .s_awready(wr_awready_flat),
        .s_wdata(wr_wdata_flat),
        .s_wlast(wr_wlast_flat),
        .s_wvalid(wr_wvalid_flat),
        .s_wready(wr_wready_flat),
        .s_bresp(wr_bresp),
        .s_bvalid(wr_bvalid_flat),
        .s_bready(wr_bready_flat),
        .m_axi_awaddr({write_bus}awaddr),
        .m_axi_awlen({write_bus}awlen),
        .m_axi_awsize({write_bus}awsize),
        .m_axi_awburst({write_bus}awburst),
        .m_axi_awvalid({write_bus}awvalid),
        .m_axi_awready({write_bus}awready),
        .m_axi_wdata({write_bus}wdata),
        .m_axi_wstrb({write_bus}wstrb),
        .m_axi_wlast({write_bus}wlast),
        .m_axi_wvalid({write_bus}wvalid),
        .m_axi_wready({write_bus}wready),
        .m_axi_bresp({write_bus}bresp),
        .m_axi_bvalid({write_bus}bvalid),
        .m_axi_bready({write_bus}bready)
    );

{register_process}
endmodule
{handle_table_module}
`default_nettype wire
"""


_DEFAULT_GENERATED_BY_SIM = "dau_build.scan_composition.generate_scan_composition_sim_sv"


def generate_scan_composition_sim_sv(
    composition: ScanComposition,
    *,
    module_name: str | None = None,
    mem_words: int = 65536,
    read_latency: int = 4,
    config_inputs: dict[str, int] | None = None,
    sources: Sequence[Path | str] | None = None,
    generated_by: str = _DEFAULT_GENERATED_BY_SIM,
) -> str:
    """Walk the same ``ScanComposition`` into its JOB-level simulation
    harness: the pipeline the shell top wires (burst reader -> fan-out ->
    per-lane optional partition filter -> core -> record writer -> write
    mux) closed by a backdoor-loaded ``dau_axi_ram_sim`` instead of an
    external M_AXI, and driven by the job-level control surface (start /
    input window / per-lane output addresses / busy / done / first-error
    status) instead of the AXI-Lite register aperture — the shape of the
    hand-written ``*_noc_sim.sv`` tops.

    ``config_inputs`` maps extra top-level input ports (name -> bit width)
    onto the harness so core config bindings can reference testbench-driven
    signals (the shared partitioner's splitters, typically) instead of
    literals. ``module_name`` defaults to the composition's shell module
    name with a ``_sim`` suffix; ``mem_words``/``read_latency`` parameterize
    the backdoor RAM. ``sources`` arms the same slang-backed interface
    validation as the shell walker."""
    _validate_composition_shape(composition)  # model_copy skips model_post_init
    if sources is not None:
        _validate_against_sources(composition, sources)
    addr_width = composition.addr_width
    burst_beats = composition.burst_beats
    data_width = composition.data_width
    if data_width != 64:
        # the JOB-level sim harness backdoor-loads a 64-bit dau_axi_ram_sim;
        # wide read tiers are validated by the shell-top generation + silicon
        # (the reader/dispatcher RTL are cocotb-proven at all tiers in dau-core)
        raise ScanCompositionError(f"the composition sim harness is 64-bit; data_width={data_width} is a shell-top/silicon path only")
    if composition.lane_enable or _config_registers(composition):
        raise ScanCompositionError("the composition sim harness has no register aperture, so it takes no lane enable or config registers")
    num_lanes = len(_windows(composition))
    lanes = range(num_lanes)
    name = module_name if module_name is not None else f"{composition.module_name}_sim"
    merged_config_inputs = dict(config_inputs or {})
    if _uses_load_phase(composition):
        # the harness has no register aperture, so the LOAD_PHASE register
        # surfaces as a testbench-driven input port
        merged_config_inputs.setdefault("load_phase", 1)
    config_input_ports = "".join(f"    input wire [{width - 1}:0] {port},\n" for port, width in merged_config_inputs.items())
    lane_port_taps = "\n".join(
        f"""    wire [{addr_width - 1}:0] lane_output_address_{i} = lane_output_address[{addr_width * (i + 1) - 1}:{addr_width * i}];
    assign lane_result_length_bytes[{32 * (i + 1) - 1}:{32 * i}] = lane_result_length_{i};
    assign lane_count[{64 * (i + 1) - 1}:{64 * i}] = lane_bar_count_{i};"""
        for i in lanes
    )
    stream_prefix = "scan"
    if composition.front_unpack is not None:
        stream_prefix = "feed"
    elif composition.front_gearbox is not None:
        stream_prefix = "geared"
    fanout_wire_decls, fanout_instance = ("", "") if _wide_direct(composition) else _fanout_sv(composition, clk="clk", stream_prefix=stream_prefix)
    front_unpack_wire_decls = _front_unpack_wire_decls_sv(composition)
    front_unpack_instance = _front_unpack_instance_sv(composition, clk="clk")
    front_gearbox_wire_decls = _front_gearbox_wire_decls_sv(composition)
    front_gearbox_instance = _front_gearbox_instance_sv(composition, clk="clk")
    front_stage_error_branch = _front_unpack_error_branch_sv(composition, error="error", error_code="error_code") + _front_gearbox_error_branch_sv(
        composition, error="error", error_code="error_code"
    )
    front_stage_error_reset = _front_unpack_error_reset_sv(composition) + _front_gearbox_error_reset_sv(composition)
    front_stage_error_latch = _front_unpack_error_latch_sv(composition) + _front_gearbox_error_latch_sv(composition)
    length_align_bits = _length_align_bits(composition)
    grid_bytes = 1 << length_align_bits
    length_ok_check = f"input_length_bytes[{length_align_bits - 1}:0] == {length_align_bits}'d0"
    # the harness has no register aperture, so the handle table's programming
    # and job-handle registers surface as testbench-driven ports — the same
    # treatment LOAD_PHASE already gets
    handle_table = composition.handle_table_capacity > 0
    handle_ports = (
        f"""    input wire handle_install,
    input wire handle_free,
    input wire [31:0] handle_index,
    input wire [{addr_width - 1}:0] handle_base,
    input wire [31:0] handle_length,
    input wire [31:0] handle_generation,
    input wire [31:0] job_handle_id,
    input wire [31:0] job_handle_generation,
"""
        if handle_table
        else ""
    )
    handle_table_decls = _handle_table_sim_state_decls_sv(addr_width) if handle_table else ""
    handle_table_block = _handle_table_block_sv(composition, addr_width=addr_width, clk="clk", rst="rst", start="start")
    handle_error_branch = _handle_table_error_branch_sv(composition, error="error", error_code="error_code")
    handle_table_module = (
        f"\n{generate_shell_handle_table_v(capacity=composition.handle_table_capacity, addr_width=addr_width)}" if handle_table else ""
    )
    unit_start_expr = "handle_go" if handle_table else "start && length_ok"
    reader_address = "handle_resolved_base" if handle_table else "input_address"
    handle_busy_term = "handle_pending || " if handle_table else ""
    handle_done_term = "handle_fail || " if handle_table else ""
    handle_done_gate = "!handle_pending && " if handle_table else ""
    lane_instances = _lane_units_sv(composition, clk="clk", writer_rst="rst", start="start")
    all_writers_done = " && ".join(f"writer_done_{i}" for i in lanes)
    any_writer_busy = " || ".join(f"writer_busy_{i}" for i in lanes)
    error_priority = _writer_error_priority_sv(composition, error="error", error_code="error_code")
    lane_count_clears = "\n".join(f"            lane_bar_count_{i} <= 64'd0;" for i in lanes)
    lane_count_start_clears = "\n".join(f"                lane_bar_count_{i} <= 64'd0;" for i in lanes)
    lane_count_latches = "\n".join(
        f"""            if (sink_status_valid_{i} && sink_status_ready_{i}) begin
                lane_bar_count_{i} <= sink_bar_count_{i};
            end"""
        for i in lanes
    )

    return f"""`default_nettype none

// GENERATED by {generated_by} — do not
// edit. Scan-composition sim harness {composition.name}: the pipeline the
// shell top wires — one scan fanned to {num_lanes} lane(s) through the shared
// write mux — behind the job-level control surface and closed by the
// backdoor AXI RAM standing in for the platform memory.
module {name} (
    input wire clk,
    input wire rst,

    input wire start,
    input wire [{addr_width - 1}:0] input_address,
    input wire [31:0] input_length_bytes,
{config_input_ports}{handle_ports}    input wire [{num_lanes * addr_width - 1}:0] lane_output_address,
    output wire busy,
    output wire done,
    output reg error,
    output reg [7:0] error_code,
    output wire [{num_lanes * 32 - 1}:0] lane_result_length_bytes,
    output wire [{num_lanes * 64 - 1}:0] lane_count,

    input wire bd_write,
    input wire [31:0] bd_index,
    input wire [63:0] bd_wdata,
    output wire [63:0] bd_rdata
);
    wire reader_busy;
    wire reader_done;
    wire reader_error;
    wire [7:0] reader_error_code;
    wire [{addr_width - 1}:0] rd_araddr;
    wire [7:0] rd_arlen;
    wire [2:0] rd_arsize;
    wire [1:0] rd_arburst;
    wire rd_arvalid;
    wire rd_arready;
    wire [63:0] rd_rdata;
    wire [1:0] rd_rresp;
    wire rd_rlast;
    wire rd_rvalid;
    wire rd_rready;
    wire scan_valid;
    wire scan_ready;
    wire [{data_width - 1}:0] scan_data;
    wire scan_last;
{front_unpack_wire_decls}{front_gearbox_wire_decls}{fanout_wire_decls}
{_wr_flat_decls_sv(composition)}
    wire [{addr_width - 1}:0] mx_awaddr;
    wire [7:0] mx_awlen;
    wire [2:0] mx_awsize;
    wire [1:0] mx_awburst;
    wire mx_awvalid;
    wire mx_awready;
    wire [63:0] mx_wdata;
    wire [7:0] mx_wstrb;
    wire mx_wlast;
    wire mx_wvalid;
    wire mx_wready;
    wire [1:0] mx_bresp;
    wire mx_bvalid;
    wire mx_bready;
{_lane_wire_decls_sv(composition)}

{lane_port_taps}

    // recover mid-stream lanes after an error before the next job
    reg prev_done;
    reg pipeline_error_reset;
    wire lane_rst = rst || pipeline_error_reset;

    // the {grid_bytes}-byte row grid is enforced before any unit starts: a rejected
    // length must not leave the writers waiting on a status
    reg length_fail;
    wire length_ok = (input_length_bytes != 32'd0) && ({length_ok_check});
    wire unit_start = {unit_start_expr};

{handle_table_decls}    assign busy = reader_busy || {handle_busy_term}{any_writer_busy};
    assign done = length_fail || {handle_done_term}({handle_done_gate}reader_done && {all_writers_done});

    always @(*) begin
        if (length_fail) begin
            error = 1'b1;
            error_code = 8'hFE;
        end{handle_error_branch} else begin
            if (reader_error) begin
                error = 1'b1;
                error_code = reader_error_code;
{front_stage_error_branch}{error_priority}
            end else begin
                error = 1'b0;
                error_code = 8'd0;
            end
        end
    end

{handle_table_block}    dau_axi_burst_reader #(
        .ADDR_WIDTH({addr_width}),
        .BURST_BEATS({burst_beats}),
        .LENGTH_ALIGN_BITS({length_align_bits})
    ) reader (
        .clk(clk),
        .rst(rst),
        .start(unit_start),
        .read_address({reader_address}),
        .read_length_bytes(input_length_bytes),
        .busy(reader_busy),
        .done(reader_done),
        .error(reader_error),
        .error_code(reader_error_code),
        .m_axi_araddr(rd_araddr),
        .m_axi_arlen(rd_arlen),
        .m_axi_arsize(rd_arsize),
        .m_axi_arburst(rd_arburst),
        .m_axi_arvalid(rd_arvalid),
        .m_axi_arready(rd_arready),
        .m_axi_rdata(rd_rdata),
        .m_axi_rresp(rd_rresp),
        .m_axi_rlast(rd_rlast),
        .m_axi_rvalid(rd_rvalid),
        .m_axi_rready(rd_rready),
        .stream_valid(scan_valid),
        .stream_ready(scan_ready),
        .stream_data(scan_data),
        .stream_last(scan_last),
        // boundary debug taps (BAR-mapped on hardware; unused in this sim)
        .dbg_first_stream_word(),
        .dbg_first_araddr(),
        .dbg_beats_while_idle(),
        .dbg_final_fifo_count()
    );

{front_unpack_instance}{front_gearbox_instance}{fanout_instance}

{lane_instances}

{_lane_flat_assigns_sv(composition)}

    dau_axi_write_mux #(
        .NUM_INPUTS({num_lanes}),
        .ADDR_WIDTH({addr_width})
    ) write_mux (
        .clk(clk),
        .rst(rst),
        .s_awaddr(wr_awaddr_flat),
        .s_awlen(wr_awlen_flat),
        .s_awvalid(wr_awvalid_flat),
        .s_awready(wr_awready_flat),
        .s_wdata(wr_wdata_flat),
        .s_wlast(wr_wlast_flat),
        .s_wvalid(wr_wvalid_flat),
        .s_wready(wr_wready_flat),
        .s_bresp(wr_bresp),
        .s_bvalid(wr_bvalid_flat),
        .s_bready(wr_bready_flat),
        .m_axi_awaddr(mx_awaddr),
        .m_axi_awlen(mx_awlen),
        .m_axi_awsize(mx_awsize),
        .m_axi_awburst(mx_awburst),
        .m_axi_awvalid(mx_awvalid),
        .m_axi_awready(mx_awready),
        .m_axi_wdata(mx_wdata),
        .m_axi_wstrb(mx_wstrb),
        .m_axi_wlast(mx_wlast),
        .m_axi_wvalid(mx_wvalid),
        .m_axi_wready(mx_wready),
        .m_axi_bresp(mx_bresp),
        .m_axi_bvalid(mx_bvalid),
        .m_axi_bready(mx_bready)
    );

    dau_axi_ram_sim #(
        .ADDR_WIDTH({addr_width}),
        .MEM_WORDS({mem_words}),
        .READ_LATENCY({read_latency})
    ) ram (
        .clk(clk),
        .rst(rst),
        .s_axi_araddr(rd_araddr),
        .s_axi_arlen(rd_arlen),
        .s_axi_arsize(rd_arsize),
        .s_axi_arburst(rd_arburst),
        .s_axi_arvalid(rd_arvalid),
        .s_axi_arready(rd_arready),
        .s_axi_rdata(rd_rdata),
        .s_axi_rresp(rd_rresp),
        .s_axi_rlast(rd_rlast),
        .s_axi_rvalid(rd_rvalid),
        .s_axi_rready(rd_rready),
        .s_axi_awaddr(mx_awaddr),
        .s_axi_awlen(mx_awlen),
        .s_axi_awsize(mx_awsize),
        .s_axi_awburst(mx_awburst),
        .s_axi_awvalid(mx_awvalid),
        .s_axi_awready(mx_awready),
        .s_axi_wdata(mx_wdata),
        .s_axi_wstrb(mx_wstrb),
        .s_axi_wlast(mx_wlast),
        .s_axi_wvalid(mx_wvalid),
        .s_axi_wready(mx_wready),
        .s_axi_bresp(mx_bresp),
        .s_axi_bvalid(mx_bvalid),
        .s_axi_bready(mx_bready),
        .bd_write(bd_write),
        .bd_index(bd_index),
        .bd_wdata(bd_wdata),
        .bd_rdata(bd_rdata)
    );

    always @(posedge clk) begin
        if (rst) begin
            prev_done <= 1'b1;
            pipeline_error_reset <= 1'b0;
            length_fail <= 1'b0;
{front_stage_error_reset}{lane_count_clears}
        end else begin
            prev_done <= done;
            pipeline_error_reset <= done && !prev_done && error;
            if (start) begin
                length_fail <= !length_ok;
{lane_count_start_clears}
            end
{front_stage_error_latch}{lane_count_latches}
        end
    end
endmodule
{handle_table_module}
`default_nettype wire
"""
