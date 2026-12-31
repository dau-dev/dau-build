from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from dau_build.scan_composition import (
    HANDLE_FAULT_BAD_ID,
    HANDLE_FAULT_OUT_OF_BOUNDS,
    HANDLE_FAULT_STALE,
    MAX_HANDLE_TABLE_CAPACITY,
    CoreInstance,
    Lane,
    RegisterLayout,
    ScanComposition,
    ScanCompositionError,
    _length_align_bits,
    generate_scan_composition_sim_sv,
    generate_scan_composition_top_sv,
    generate_shell_handle_table_v,
    handle_table_index_width,
)

_FIXTURES = Path(__file__).parent / "fixtures" / "scan_composition"


def _bar_noc_composition() -> ScanComposition:
    """The broadcast-NoC shape: four lanes of key partition filter
    (key & 3 == lane) feeding a fused bar core in last-driven mode."""
    return ScanComposition(
        name="bar-noc-4",
        module_name="dau_mm_bar_noc_job",
        lanes=tuple(
            Lane(
                cores=(
                    CoreInstance(module="dau_pair_key_filter", config={"cfg_key_mask": "32'd3", "cfg_key_match": f"32'd{lane}"}, lane_partition=True),
                    CoreInstance(module="dau_bar_aggregation", config={"cfg_mode": "2'd0", "cfg_row_count": "64'd0"}),
                ),
                count_port="bar_count",
            )
            for lane in range(4)
        ),
    )


def _sorted_scan_composition() -> ScanComposition:
    """The range-partitioned shape: a shared range partitioner routing each
    row to one of four filterless sorter lanes."""
    return ScanComposition(
        name="sorted-scan",
        module_name="dau_mm_sorted_scan_job",
        lanes=tuple(Lane(cores=(CoreInstance(module="dau_bitonic_sorter"),), count_port="sorted_count") for _ in range(4)),
        partitioner=CoreInstance(
            module="dau_range_partitioner",
            config={"cfg_splitters": "{32'h0000001E, 32'h00000014, 32'h0000000A}"},
        ),
        sort_capacity=16,  # caller-computed capability data (the sorter's batch row capacity)
    )


def test_bar_noc_top_matches_golden() -> None:
    """Byte-identity golden: the walker's output is pinned so no refactor
    can change a byte of the generated top unnoticed."""
    assert generate_scan_composition_top_sv(_bar_noc_composition(), platform_id="PRB1") == (_FIXTURES / "bar_noc_4.v").read_text()


def test_sorted_scan_top_matches_golden() -> None:
    assert generate_scan_composition_top_sv(_sorted_scan_composition(), platform_id="PRB1") == (_FIXTURES / "sorted_scan.v").read_text()


def test_platform_id_threads_into_the_identity_parameter() -> None:
    """The platform's wire id encodes little-endian into the top's PLATFORM_ID
    parameter and overrides the identity block."""
    default = generate_scan_composition_top_sv(_bar_noc_composition(), platform_id="PRB1")
    assert "parameter [31:0] PLATFORM_ID = 32'h31425250," in default  # "PRB1"
    assert ".PLATFORM_ID(PLATFORM_ID)," in default

    other = generate_scan_composition_top_sv(_bar_noc_composition(), platform_id="PRB2")
    assert "parameter [31:0] PLATFORM_ID = 32'h32425250," in other  # "PRB2"

    with pytest.raises(ValueError, match="1 to 4 ASCII bytes"):
        generate_scan_composition_top_sv(_bar_noc_composition(), platform_id="TOOLONG")


def test_capability_words_are_caller_data_and_default_to_unadvertised() -> None:
    """The identity block advertises exactly what the composer computed:
    the bitmaps default to zero (never a static advertisement), the lane
    count is always the composed lane count, and non-default words flow
    into the top parameters and the identity instance."""
    default = generate_scan_composition_top_sv(_bar_noc_composition(), platform_id="PRB1")
    assert "    parameter [31:0] OPERATOR_BITMAP = 32'h00000000,\n" in default
    assert "    parameter [31:0] LANE_COUNT = 32'd4,\n" in default
    assert "    parameter [31:0] HOST_OPCODE_BITMAP = 32'h00000000,\n" in default
    assert "    parameter [31:0] SORT_CAPACITY = 32'd0,\n" in default
    # unstamped by default: a composition only advertises an identity when
    # its composer computed one, exactly like the bitmaps
    assert "    parameter [63:0] BUILD_ID = 64'h0000000000000000\n" in default

    composed = generate_scan_composition_top_sv(
        _bar_noc_composition().model_copy(update={"operator_bitmap": 0x1E, "host_opcode_bitmap": 0x20, "sort_capacity": 16, "build_id": 0xDEADBEEF}),
        platform_id="PRB1",
    )
    assert "    parameter [31:0] OPERATOR_BITMAP = 32'h0000001E,\n" in composed
    assert "    parameter [31:0] HOST_OPCODE_BITMAP = 32'h00000020,\n" in composed
    assert "    parameter [31:0] SORT_CAPACITY = 32'd16,\n" in composed
    assert "    parameter [63:0] BUILD_ID = 64'h00000000DEADBEEF\n" in composed
    for parameter in ("OPERATOR_BITMAP", "LANE_COUNT", "HOST_OPCODE_BITMAP", "SORT_CAPACITY"):
        assert f"        .{parameter}({parameter}),\n" in composed or f"        .{parameter}({parameter})\n" in composed


def test_generated_by_names_the_banner_only() -> None:
    """``generated_by`` swaps the generator name in the banner and changes
    nothing else — callers re-hosting the walker keep byte-identity."""
    default = generate_scan_composition_top_sv(_bar_noc_composition(), platform_id="PRB1")
    renamed = generate_scan_composition_top_sv(_bar_noc_composition(), generated_by="other.walker", platform_id="PRB1")
    differing = [(a, b) for a, b in zip(default.splitlines(), renamed.splitlines()) if a != b]
    assert differing == [
        (
            "// GENERATED by dau_build.scan_composition.generate_scan_composition_top_sv — do not",
            "// GENERATED by other.walker — do not",
        )
    ]


def test_bar_noc_sim_matches_golden() -> None:
    """Byte-identity golden for the sim harness walked from the same
    composition data as the shell top."""
    assert generate_scan_composition_sim_sv(_bar_noc_composition()) == (_FIXTURES / "bar_noc_4_sim.v").read_text()


def test_sorted_scan_sim_matches_golden() -> None:
    """The partitioned shape's harness surfaces the splitters as a
    testbench-driven config input instead of a literal binding."""
    composition = _sorted_scan_composition().model_copy(
        update={"partitioner": CoreInstance(module="dau_range_partitioner", config={"cfg_splitters": "cfg_splitters"})}
    )
    text = generate_scan_composition_sim_sv(composition, config_inputs={"cfg_splitters": 96})
    assert text == (_FIXTURES / "sorted_scan_sim.v").read_text()
    assert "    input wire [95:0] cfg_splitters,\n" in text
    assert ".cfg_splitters(cfg_splitters)," in text


def test_sim_module_name_defaults_to_shell_name_with_sim_suffix() -> None:
    text = generate_scan_composition_sim_sv(_bar_noc_composition())
    assert "module dau_mm_bar_noc_job_sim (" in text
    renamed = generate_scan_composition_sim_sv(_bar_noc_composition(), module_name="dau_bar_bench")
    assert "module dau_bar_bench (" in renamed


def test_sim_harness_carries_the_job_control_surface() -> None:
    """The bar-noc-sim control surface: length-grid gate, unit_start,
    lane_rst error recovery, first-error-wins, backdoor RAM."""
    text = generate_scan_composition_sim_sv(_bar_noc_composition(), mem_words=4096, read_latency=2)
    assert "wire length_ok = (input_length_bytes != 32'd0) && (input_length_bytes[3:0] == 4'd0);" in text
    assert "wire unit_start = start && length_ok;" in text
    assert "wire lane_rst = rst || pipeline_error_reset;" in text
    assert "pipeline_error_reset <= done && !prev_done && error;" in text
    assert "error_code = 8'hFE;" in text
    assert ".MEM_WORDS(4096)" in text
    assert ".READ_LATENCY(2)" in text
    # no register aperture in the harness: the job surface is direct ports
    assert "s_axi_aclk" not in text
    assert "ADDR_JOB_CONTROL" not in text
    assert "dau_identity_registers" not in text


def test_register_layout_defaults_place_the_lane_block() -> None:
    layout = RegisterLayout()
    assert layout.lane_register(0, layout.lane_output_address_low) == 0x100
    assert layout.lane_register(3, layout.lane_error) == 0x170


def test_register_layout_drives_the_emitted_localparams() -> None:
    composition = _bar_noc_composition().model_copy(update={"registers": RegisterLayout(lane_base=0x200, lane_stride=0x40)})
    text = generate_scan_composition_top_sv(composition, platform_id="PRB1")
    assert "localparam [11:0] ADDR_LANE0_OUTPUT_ADDRESS = 12'h200;" in text
    assert "localparam [11:0] ADDR_LANE1_OUTPUT_ADDRESS = 12'h240;" in text


def test_composition_needs_a_lane() -> None:
    # pydantic surfaces model_post_init errors as ValidationError
    with pytest.raises(ValidationError, match="at least one lane"):
        ScanComposition(name="empty", module_name="dau_empty", lanes=())
    with pytest.raises(ValidationError, match="at least one core"):
        ScanComposition(name="empty", module_name="dau_empty", lanes=(Lane(cores=(), count_port="row_count"),))


def test_a_lane_reads_its_partition_chain_and_sink_from_the_core_order() -> None:
    key_filter = CoreInstance(module="dau_pair_key_filter", lane_partition=True)
    stage = CoreInstance(module="dau_row_map_alu")
    sink = CoreInstance(module="dau_field_sum_aggregation")

    lane = Lane(cores=(key_filter, stage, sink), count_port="agg_count")
    assert (lane.partition, lane.chain, lane.sink) == (key_filter, (stage,), sink)

    # a partition filter is the FIRST core; anywhere else it is a chain stage
    lane = Lane(cores=(stage, key_filter, sink), count_port="agg_count")
    assert (lane.partition, lane.chain, lane.sink) == (None, (stage, key_filter), sink)

    # a lane of one core is its sink, whatever the core is
    lane = Lane(cores=(key_filter,), count_port="row_count")
    assert (lane.partition, lane.chain, lane.sink) == (None, (), key_filter)


def test_shared_partitioner_excludes_lane_partitions() -> None:
    with pytest.raises(ValidationError, match="shared partitioner"):
        ScanComposition(
            name="conflict",
            module_name="dau_conflict",
            lanes=(
                Lane(
                    cores=(
                        CoreInstance(module="dau_filter", lane_partition=True),
                        CoreInstance(module="dau_core"),
                    ),
                    count_port="row_count",
                ),
            ),
            partitioner=CoreInstance(module="dau_partitioner"),
        )


def _chained_composition() -> ScanComposition:
    """A lane with a two-stage mid-lane chain (filter -> map) ahead of the
    terminal core, plus a chainless lane to pin cross-lane independence."""
    return ScanComposition(
        name="chained",
        module_name="dau_chained_job",
        lanes=(
            Lane(
                cores=(
                    CoreInstance(module="dau_key_filter", config={"cfg_key_match": "32'd0"}, lane_partition=True),
                    CoreInstance(module="dau_stage_filter", config={"cfg_op": "3'd1"}),
                    CoreInstance(module="dau_stage_map", config={"cfg_shift": "5'd15"}),
                    CoreInstance(module="dau_terminal_core", config={"cfg_mode": "2'd0"}),
                ),
                count_port="row_count",
            ),
            Lane(cores=(CoreInstance(module="dau_terminal_core"),), count_port="row_count"),
        ),
    )


def test_chain_stages_wire_front_to_terminal_in_order() -> None:
    text = generate_scan_composition_top_sv(_chained_composition(), platform_id="PRB1")
    # stage 0 consumes the lane front, stage 1 consumes stage 0, the
    # terminal core consumes stage 1
    assert "    dau_stage_filter chain_0_0 (" in text
    assert ".input_valid(filt_out_valid_0)," in text
    assert "    dau_stage_map chain_0_1 (" in text
    assert ".input_valid(chain0_out_valid_0)," in text
    assert ".output_valid(chain1_out_valid_0)," in text
    core_block = text.split("dau_terminal_core sink_0 (")[1].split(");")[0]
    assert ".input_valid(chain1_out_valid_0)," in core_block
    # config bindings land on their stages
    assert ".cfg_op(3'd1)," in text
    assert ".cfg_shift(5'd15)," in text
    # the chainless lane still consumes its front directly
    core1_block = text.split("dau_terminal_core sink_1 (")[1].split(");")[0]
    assert ".input_valid(filt_out_valid_1)," in core1_block
    assert "chain0_out_valid_1" not in text


def test_chain_status_mux_is_upstream_first() -> None:
    text = generate_scan_composition_top_sv(_chained_composition(), platform_id="PRB1")
    assert "assign unit_status_valid_0 = sink_status_valid_0 || filt_status_valid_0 || chain0_status_valid_0 || chain1_status_valid_0;" in text
    assert (
        "assign unit_status_error_0 = filt_status_valid_0 ? filt_status_error_0 : "
        "chain0_status_valid_0 ? chain0_status_error_0 : "
        "chain1_status_valid_0 ? chain1_status_error_0 : sink_status_error_0;"
    ) in text
    assert "assign filt_status_ready_0 = unit_status_ready_0 && filt_status_valid_0;" in text
    assert "assign chain0_status_ready_0 = unit_status_ready_0 && !filt_status_valid_0 && chain0_status_valid_0;" in text
    assert "assign chain1_status_ready_0 = unit_status_ready_0 && !filt_status_valid_0 && !chain0_status_valid_0 && chain1_status_valid_0;" in text
    assert "assign sink_status_ready_0 = unit_status_ready_0 && !filt_status_valid_0 && !chain0_status_valid_0 && !chain1_status_valid_0;" in text
    # the chainless lane keeps the plain forwarding glue
    assert "assign unit_status_valid_1 = sink_status_valid_1;" in text


def test_filterless_chained_lane_muxes_chain_before_core() -> None:
    composition = ScanComposition(
        name="chained-filterless",
        module_name="dau_chained_filterless_job",
        lanes=(
            Lane(
                cores=(
                    CoreInstance(module="dau_stage_filter"),
                    CoreInstance(module="dau_terminal_core"),
                ),
                count_port="row_count",
            ),
        ),
    )
    text = generate_scan_composition_top_sv(composition, platform_id="PRB1")
    assert "assign unit_status_valid_0 = sink_status_valid_0 || chain0_status_valid_0;" in text
    assert "assign chain0_status_ready_0 = unit_status_ready_0 && chain0_status_valid_0;" in text
    assert "assign sink_status_ready_0 = unit_status_ready_0 && !chain0_status_valid_0;" in text


def test_sim_harness_carries_the_same_chain() -> None:
    text = generate_scan_composition_sim_sv(_chained_composition())
    assert "    dau_stage_filter chain_0_0 (" in text
    assert "    dau_stage_map chain_0_1 (" in text
    core_block = text.split("dau_terminal_core sink_0 (")[1].split(");")[0]
    assert ".input_valid(chain1_out_valid_0)," in core_block


def test_param_override_emits_on_the_core_and_param_less_stays_byte_identical() -> None:
    """A core carrying params emits a ``#(.KEY_SPACE(N))`` override between
    the module name and instance; a param-less composition emits exactly as
    before (the byte-identity goldens above pin that)."""
    # the exact "module sink_0 (" substring proves there is no #(...) wedged
    # between the module name and the instance name for a param-less core
    param_free = generate_scan_composition_top_sv(_bar_noc_composition(), platform_id="PRB1")
    assert "    dau_bar_aggregation sink_0 (" in param_free

    membership = ScanComposition(
        name="membership",
        module_name="dau_mm_membership_job",
        lanes=(
            Lane(
                cores=(
                    CoreInstance(module="dau_key_membership_filter", params={"KEY_SPACE": 6_000_000}),
                    CoreInstance(module="dau_field_sum_aggregation", config={"cfg_field_mask": "4'b0010"}),
                ),
                count_port="aggregated_count",
            ),
        ),
    )
    text = generate_scan_composition_top_sv(membership, platform_id="PRB1")
    assert "    dau_key_membership_filter #(\n        .KEY_SPACE(6000000)\n    ) chain_0_0 (" in text
    # the param-less terminal core carries no override
    assert "    dau_field_sum_aggregation sink_0 (" in text


def test_param_override_emits_on_partition_and_terminal_core_slots() -> None:
    composition = ScanComposition(
        name="param-slots",
        module_name="dau_mm_param_slots_job",
        lanes=(
            Lane(
                cores=(
                    CoreInstance(module="dau_key_filter", params={"KEY_SPACE": 128}, lane_partition=True),
                    CoreInstance(module="dau_terminal_core", params={"KEY_SPACE": 2048}),
                ),
                count_port="row_count",
            ),
        ),
    )
    text = generate_scan_composition_top_sv(composition, platform_id="PRB1")
    assert "    dau_key_filter #(\n        .KEY_SPACE(128)\n    ) partition_0 (" in text
    assert "    dau_terminal_core #(\n        .KEY_SPACE(2048)\n    ) sink_0 (" in text


def test_param_override_emits_on_the_shared_partitioner() -> None:
    # a param-less shared partitioner emits only the derived NUM_PARTITIONS (byte-identical)
    plain = generate_scan_composition_top_sv(_sorted_scan_composition(), platform_id="PRB1")
    assert "    dau_range_partitioner #(\n        .NUM_PARTITIONS(4)\n    ) partitioner (" in plain
    # custom params append after NUM_PARTITIONS
    with_params = _sorted_scan_composition().model_copy(
        update={"partitioner": CoreInstance(module="dau_range_partitioner", config={"cfg_splitters": "s"}, params={"KEY_SPACE": 4096})}
    )
    text = generate_scan_composition_top_sv(with_params, platform_id="PRB1")
    assert "    dau_range_partitioner #(\n        .NUM_PARTITIONS(4),\n        .KEY_SPACE(4096)\n    ) partitioner (" in text


def test_shared_partitioner_rejects_a_num_partitions_param_override() -> None:
    composition = _sorted_scan_composition().model_copy(
        update={"partitioner": CoreInstance(module="dau_range_partitioner", config={"cfg_splitters": "s"}, params={"NUM_PARTITIONS": 8})}
    )
    with pytest.raises(ScanCompositionError, match="NUM_PARTITIONS is derived"):
        generate_scan_composition_top_sv(composition, platform_id="PRB1")


def test_param_less_goldens_are_untouched_by_the_param_channel() -> None:
    """The param channel adds a field that defaults empty: every existing
    golden must still match byte-for-byte (this repeats the golden asserts to
    pin them against the param-channel change explicitly)."""
    assert generate_scan_composition_top_sv(_bar_noc_composition(), platform_id="PRB1") == (_FIXTURES / "bar_noc_4.v").read_text()
    assert generate_scan_composition_top_sv(_sorted_scan_composition(), platform_id="PRB1") == (_FIXTURES / "sorted_scan.v").read_text()
    assert generate_scan_composition_sim_sv(_bar_noc_composition()) == (_FIXTURES / "bar_noc_4_sim.v").read_text()


_FRONT_UNPACK_CONFIG = {
    "cfg_field0_offset": "6'd0",
    "cfg_field0_width": "6'd32",
    "cfg_field0_signed": "1'b0",
    "cfg_field1_offset": "6'd32",
    "cfg_field1_width": "6'd27",
    "cfg_field1_signed": "1'b0",
    "cfg_field2_offset": "6'd0",
    "cfg_field2_width": "6'd1",
    "cfg_field2_signed": "1'b0",
    "cfg_field3_offset": "6'd0",
    "cfg_field3_width": "6'd1",
    "cfg_field3_signed": "1'b0",
    "cfg_bypass": "1'b0",
}


def _front_unpacked_composition() -> ScanComposition:
    """The bar-noc shape with a packed-row front unpacker between the burst
    reader and the broadcast fan-out."""
    return _bar_noc_composition().model_copy(update={"front_unpack": CoreInstance(module="dau_row_unpack", config=dict(_FRONT_UNPACK_CONFIG))})


def test_front_unpack_wires_reader_through_unpacker_to_the_fanout() -> None:
    text = generate_scan_composition_top_sv(_front_unpacked_composition(), platform_id="PRB1")
    # the reader is unchanged: it still drives the scan_* stream
    assert ".stream_valid(scan_valid)," in text
    # the unpacker consumes the reader's scan_* stream ...
    unpack_block = text.split("dau_row_unpack front_unpack (")[1].split(");")[0]
    assert ".input_valid(scan_valid)," in unpack_block
    assert ".input_ready(scan_ready)," in unpack_block
    assert ".input_data(scan_data)," in unpack_block
    assert ".input_last(scan_last)," in unpack_block
    # ... and emits the widened feed_* stream
    assert ".output_valid(feed_valid)," in unpack_block
    assert ".output_ready(feed_ready)," in unpack_block
    assert ".output_data(feed_data)," in unpack_block
    assert ".output_last(feed_last)," in unpack_block
    # its config carries the four field descriptors + cfg_bypass
    assert ".cfg_field1_offset(6'd32)," in unpack_block
    assert ".cfg_bypass(1'b0)," in unpack_block
    # the broadcast fan-out now consumes the unpacker's output, not the reader's
    bcast_block = text.split("dau_stream_broadcast #(")[1].split(");")[0]
    assert ".input_valid(feed_valid)," in bcast_block
    assert ".input_ready(feed_ready)," in bcast_block
    assert ".input_data(feed_data)," in bcast_block
    assert ".input_last(feed_last)," in bcast_block
    # the unpacker sits between the reader and the fan-out in the emission
    assert text.index("dau_axi_burst_reader") < text.index("dau_row_unpack front_unpack (") < text.index("dau_stream_broadcast #(")
    # the feed_* stream wires are declared
    assert "    wire feed_valid;\n    wire feed_ready;\n    wire [63:0] feed_data;\n    wire feed_last;\n" in text


def _wide_front_composition() -> ScanComposition:
    """The rows/cycle-axis shape: a 128-bit front unpacker (OUT_WIDTH=128, one
    whole quad row per beat) feeding a key-mask dispatcher (IN_WIDTH=128) that
    routes each row to one of four filterless lanes."""
    return ScanComposition(
        name="bar-noc-wide",
        module_name="dau_mm_bar_noc_wide_job",
        lanes=tuple(
            Lane(cores=(CoreInstance(module="dau_bar_aggregation", config={"cfg_mode": "2'd0", "cfg_row_count": "64'd0"}),), count_port="bar_count")
            for _ in range(4)
        ),
        partitioner=CoreInstance(module="dau_key_mask_dispatcher", params={"IN_WIDTH": 128}),
        front_unpack=CoreInstance(module="dau_row_unpack", config=dict(_FRONT_UNPACK_CONFIG), params={"OUT_WIDTH": 128}),
    )


def test_wide_front_widens_the_feed_and_threads_the_width_params() -> None:
    # the feed stream is declared at the front unpacker's OUT_WIDTH and both
    # width params land on their instances via the module-parameter channel
    text = generate_scan_composition_top_sv(_wide_front_composition(), platform_id="PRB1")
    assert "    wire feed_valid;\n    wire feed_ready;\n    wire [127:0] feed_data;\n    wire feed_last;\n" in text
    assert "dau_row_unpack #(\n        .OUT_WIDTH(128)\n    )" in text
    dispatcher_block = text.split("dau_key_mask_dispatcher #(")[1].split(");")[0]
    assert ".NUM_PARTITIONS(4)" in dispatcher_block
    assert ".IN_WIDTH(128)" in dispatcher_block
    assert ".input_data(feed_data)," in dispatcher_block
    # per-lane taps stay the 64-bit two-beat framing (no operator widens)
    assert "assign filt_out_data_0 = part_out_data[63:0];" in text
    # the sim harness mirrors the same width
    sim = generate_scan_composition_sim_sv(_wide_front_composition())
    assert "wire [127:0] feed_data;" in sim


def test_wide_front_requires_a_matching_wide_fanout() -> None:
    # broadcast is 64-bit only: a wide front with no shared partitioner is
    # rejected, as is any feed/fan-out width mismatch (either direction).
    # Constructed directly — model_copy skips model_post_init validation.
    wide_unpack = CoreInstance(module="dau_row_unpack", config=dict(_FRONT_UNPACK_CONFIG), params={"OUT_WIDTH": 128})
    plain_lanes = tuple(
        Lane(cores=(CoreInstance(module="dau_bar_aggregation", config={"cfg_mode": "2'd0", "cfg_row_count": "64'd0"}),), count_port="bar_count")
        for _ in range(4)
    )
    with pytest.raises(ValidationError, match="needs a shared partitioner"):
        ScanComposition(name="bad", module_name="dau_bad", lanes=plain_lanes, front_unpack=wide_unpack)
    with pytest.raises(ValidationError, match="widths must agree"):
        ScanComposition(
            name="bad",
            module_name="dau_bad",
            lanes=plain_lanes,
            partitioner=CoreInstance(module="dau_key_mask_dispatcher"),
            front_unpack=wide_unpack,
        )
    with pytest.raises(ValidationError, match="feed stream is 64-bit"):
        ScanComposition(
            name="bad",
            module_name="dau_bad",
            lanes=plain_lanes,
            partitioner=CoreInstance(module="dau_key_mask_dispatcher", params={"IN_WIDTH": 128}),
        )
    with pytest.raises(ValidationError, match="OUT_WIDTH must be 64/128/256/512/1024"):
        ScanComposition(
            name="bad",
            module_name="dau_bad",
            lanes=plain_lanes,
            partitioner=CoreInstance(module="dau_key_mask_dispatcher", params={"IN_WIDTH": 128}),
            front_unpack=CoreInstance(module="dau_row_unpack", config=dict(_FRONT_UNPACK_CONFIG), params={"OUT_WIDTH": 96}),
        )


def _load_phase_composition() -> ScanComposition:
    """The q3 shape: one lane, a phase-bound membership filter at chain[0]
    ahead of the terminal core — the LOAD_PHASE register drives cfg_load."""
    return ScanComposition(
        name="membership-scan",
        module_name="dau_mm_membership_job",
        lanes=(
            Lane(
                cores=(
                    CoreInstance(
                        module="dau_key_membership_filter",
                        config={"cfg_load": "load_phase", "cfg_mode": "1'b0", "cfg_kind": "2'd1"},
                    ),
                    CoreInstance(module="dau_bar_aggregation", config={"cfg_mode": "2'd0", "cfg_row_count": "64'd0"}),
                ),
                count_port="bar_count",
            ),
        ),
    )


def test_load_phase_binding_emits_the_register_and_drives_cfg_load() -> None:
    text = generate_scan_composition_top_sv(_load_phase_composition(), platform_id="PRB1")
    # the register: declared, decoded at 0x084, reset to probe, readable
    assert "    reg load_phase;\n" in text
    assert "    localparam [11:0] ADDR_LOAD_PHASE = 12'h084;" in text
    assert "                    ADDR_LOAD_PHASE: load_phase <= write_data[0];" in text
    assert "                    ADDR_LOAD_PHASE: s_axi_rdata <= {31'd0, load_phase};" in text
    assert "            load_phase <= 1'b0;" in text
    # the binding: the membership core's cfg_load is driven by the register
    membership_block = text.split("dau_key_membership_filter")[1].split(");")[0]
    assert ".cfg_load(load_phase)," in membership_block


def test_load_phase_sim_harness_surfaces_the_register_as_a_port() -> None:
    # the harness has no register aperture: LOAD_PHASE surfaces as a
    # testbench-driven 1-bit input port bound to the same cfg_load
    sim = generate_scan_composition_sim_sv(_load_phase_composition())
    assert "    input wire [0:0] load_phase,\n" in sim
    assert ".cfg_load(load_phase)," in sim


_BYPASSED_ALU = CoreInstance(
    module="dau_row_map_alu",
    config={"cfg_op": "3'd0", "cfg_dst_field": "2'd1", "cfg_src_a_field": "2'd1", "cfg_src_b_field": "2'd2", "cfg_shift": "5'd0"},
)


def _load_behind_composition() -> ScanComposition:
    """The q3 shape with two row stages ahead of the membership filter."""
    plain = _load_phase_composition()
    (lane,) = plain.lanes
    return plain.model_copy(update={"lanes": (lane.model_copy(update={"cores": (_BYPASSED_ALU, _BYPASSED_ALU, *lane.cores)}),)})


@pytest.mark.parametrize("sim", [False, True])
def test_a_load_core_behind_row_stages_takes_the_image_past_them(sim: bool) -> None:
    composition = _load_behind_composition()
    text = generate_scan_composition_sim_sv(composition) if sim else generate_scan_composition_top_sv(composition, platform_id="PRB1")
    # while the phase is set the lane's input goes to the load core, the stage
    # ahead of it holds its output and the first stage sees no row
    assert (
        "    wire ahead_ready_0;\n"
        "    wire load_ready_0;\n"
        "    assign filt_out_ready_0 = load_phase ? load_ready_0 : ahead_ready_0;\n"
        "    assign chain1_out_ready_0 = !load_phase && load_ready_0;\n"
    ) in text
    first = text.split("dau_row_map_alu chain_0_0 (")[1].split(");")[0]
    assert "        .input_valid(filt_out_valid_0 && !load_phase),\n        .input_ready(ahead_ready_0),\n" in first
    second = text.split("dau_row_map_alu chain_0_1 (")[1].split(");")[0]
    assert "        .input_valid(chain0_out_valid_0),\n        .input_ready(chain0_out_ready_0),\n" in second
    load = text.split("dau_key_membership_filter chain_0_2 (")[1].split(");")[0]
    assert (
        "        .cfg_load(load_phase),\n"
        "        .cfg_mode(1'b0),\n"
        "        .cfg_kind(2'd1),\n"
        "        .input_valid(load_phase ? filt_out_valid_0 : chain1_out_valid_0),\n"
        "        .input_ready(load_ready_0),\n"
        "        .input_data(load_phase ? filt_out_data_0 : chain1_out_data_0),\n"
        "        .input_last(load_phase ? filt_out_last_0 : chain1_out_last_0),\n"
    ) in load


def test_a_load_core_first_in_its_lane_takes_no_bypass() -> None:
    assert "ahead_ready" not in generate_scan_composition_top_sv(_load_phase_composition(), platform_id="PRB1")


def test_load_phase_free_composition_stays_byte_identical() -> None:
    # no load binding -> no register, no decl, no decode (the pinned goldens
    # already prove byte-identity; this pins the register's absence)
    text = generate_scan_composition_top_sv(_bar_noc_composition(), platform_id="PRB1")
    assert "load_phase" not in text
    assert "ADDR_LOAD_PHASE" not in text


def test_load_phase_shape_rules_mirror_the_walker() -> None:
    membership = CoreInstance(module="dau_key_membership_filter", config={"cfg_load": "load_phase", "cfg_mode": "1'b0", "cfg_kind": "2'd1"})
    plain = Lane(cores=(CoreInstance(module="dau_bar_aggregation", config={"cfg_mode": "2'd0", "cfg_row_count": "64'd0"}),), count_port="bar_count")
    loaded = plain.model_copy(update={"cores": (membership, *plain.cores)})
    # the reserved symbol anywhere but a chain stage's cfg_load is rejected
    with pytest.raises(ValidationError, match="only a lane's chain stage may bind cfg_load"):
        ScanComposition(
            name="bad",
            module_name="dau_bad",
            lanes=(
                plain.model_copy(
                    update={
                        "cores": (
                            CoreInstance(module="dau_pair_key_filter", config={"cfg_key_mask": "load_phase"}, lane_partition=True),
                            *plain.cores,
                        )
                    }
                ),
            ),
        )
    # non-uniform lanes rejected
    with pytest.raises(ValidationError, match="EVERY lane"):
        ScanComposition(name="bad", module_name="dau_bad", lanes=(loaded, plain))
    # a load core behind a row stage loads past it, and a lane takes one
    behind = loaded.model_copy(update={"cores": (_BYPASSED_ALU, *loaded.cores)})
    ScanComposition(name="ok", module_name="dau_ok", lanes=(behind, loaded))
    with pytest.raises(ValidationError, match="one load core"):
        ScanComposition(name="bad", module_name="dau_bad", lanes=(behind.model_copy(update={"cores": (membership, *behind.cores)}),))
    # a partition filter would filter the image
    with pytest.raises(ValidationError, match="partition filters"):
        ScanComposition(
            name="bad",
            module_name="dau_bad",
            lanes=(
                loaded.model_copy(
                    update={
                        "cores": (
                            CoreInstance(
                                module="dau_pair_key_filter", config={"cfg_key_mask": "32'd3", "cfg_key_match": "32'd0"}, lane_partition=True
                            ),
                            *loaded.cores,
                        )
                    }
                ),
            ),
        )
    # generators re-check a model-copied composition
    broken = _load_phase_composition().model_copy(update={"front_unpack": CoreInstance(module="dau_row_unpack", config=dict(_FRONT_UNPACK_CONFIG))})
    with pytest.raises(ScanCompositionError, match="front unpacker"):
        generate_scan_composition_top_sv(broken, platform_id="PRB1")


def test_generators_revalidate_a_model_copied_composition() -> None:
    # model_copy(update=...) skips model_post_init, so BOTH generators must
    # re-check shape/width coherence — an incoherent copy must never emit
    # width-broken Verilog
    wide_unpack = CoreInstance(module="dau_row_unpack", config=dict(_FRONT_UNPACK_CONFIG), params={"OUT_WIDTH": 128})
    broadcast_mismatch = _bar_noc_composition().model_copy(update={"front_unpack": wide_unpack})
    with pytest.raises(ScanCompositionError, match="needs a shared partitioner"):
        generate_scan_composition_top_sv(broadcast_mismatch, platform_id="PRB1")
    with pytest.raises(ScanCompositionError, match="needs a shared partitioner"):
        generate_scan_composition_sim_sv(broadcast_mismatch)
    narrow_fanout = _wide_front_composition().model_copy(update={"partitioner": CoreInstance(module="dau_key_mask_dispatcher")})
    with pytest.raises(ScanCompositionError, match="widths must agree"):
        generate_scan_composition_top_sv(narrow_fanout, platform_id="PRB1")
    with pytest.raises(ScanCompositionError, match="widths must agree"):
        generate_scan_composition_sim_sv(narrow_fanout)
    bad_width = _wide_front_composition().model_copy(update={"partitioner": CoreInstance(module="dau_key_mask_dispatcher", params={"IN_WIDTH": 96})})
    with pytest.raises(ScanCompositionError, match="IN_WIDTH must be one of"):
        generate_scan_composition_top_sv(bad_width, platform_id="PRB1")


def test_front_unpack_status_is_latched_and_folded_into_job_error() -> None:
    text = generate_scan_composition_top_sv(_front_unpacked_composition(), platform_id="PRB1")
    # the front-stage status close-out is consumed (ready tied high) ...
    assert "assign front_unpack_status_ready = 1'b1;" in text
    # ... latched sticky (the close-out is a one-cycle pulse) ...
    assert "    reg front_unpack_error;\n    reg [7:0] front_unpack_error_code;\n" in text
    assert (
        "            if (front_unpack_status_valid && front_unpack_status_error) begin\n"
        "                front_unpack_error <= 1'b1;\n"
        "                front_unpack_error_code <= front_unpack_status_error_code;\n"
        "            end\n"
    ) in text
    # cleared ONLY at peripheral reset, never on job start: a torn/bad-config feed
    # hangs the lane writers (no last arrives) and they recover only on reset, so the
    # latched error must persist until reset (regression: no job-start clear)
    assert "                front_unpack_error <= 1'b0;\n" not in text  # no 16-space job-start clear
    assert "            front_unpack_error <= 1'b0;\n" in text  # the 12-space reset clear remains
    # ... and surfaced into the job error mux after the reader, before the
    # lane writers (first-error-wins), reading the sticky reg
    assert (
        "            if (reader_error) begin\n"
        "                job_error = 1'b1;\n"
        "                job_error_code = reader_error_code;\n"
        "            end else if (front_unpack_error) begin\n"
        "                job_error = 1'b1;\n"
        "                job_error_code = front_unpack_error_code;\n"
        "            end else if (writer_error_0) begin\n"
    ) in text


def test_front_unpack_relaxes_the_length_grid_to_eight_bytes() -> None:
    # packed rows are one 8-byte word each, so a front-unpack composition
    # accepts an 8-byte length grid (an odd packed-row count would round to a
    # non-16-multiple length and be rejected on the 16-byte quad grid)
    packed = generate_scan_composition_top_sv(_front_unpacked_composition(), platform_id="PRB1")
    assert "wire length_ok = (input_length_bytes != 32'd0) && (input_length_bytes[2:0] == 3'd0);" in packed
    assert ".LENGTH_ALIGN_BITS(3)" in packed
    assert "// the 8-byte row grid is enforced" in packed
    # the sim harness matches
    packed_sim = generate_scan_composition_sim_sv(_front_unpacked_composition())
    assert "wire length_ok = (input_length_bytes != 32'd0) && (input_length_bytes[2:0] == 3'd0);" in packed_sim
    assert ".LENGTH_ALIGN_BITS(3)" in packed_sim
    # a front-unpack-less composition keeps the 16-byte quad grid
    plain = generate_scan_composition_top_sv(_bar_noc_composition(), platform_id="PRB1")
    assert "wire length_ok = (input_length_bytes != 32'd0) && (input_length_bytes[3:0] == 4'd0);" in plain
    assert ".LENGTH_ALIGN_BITS(4)" in plain
    assert "// the 16-byte row grid is enforced" in plain


def test_front_unpack_with_a_shared_partitioner_feeds_the_partitioner() -> None:
    composition = _sorted_scan_composition().model_copy(
        update={"front_unpack": CoreInstance(module="dau_row_unpack", config=dict(_FRONT_UNPACK_CONFIG))}
    )
    text = generate_scan_composition_top_sv(composition, platform_id="PRB1")
    part_block = text.split(") partitioner (")[1].split(");")[0]
    assert ".input_valid(feed_valid)," in part_block
    assert ".input_last(feed_last)," in part_block
    assert text.index("dau_row_unpack front_unpack (") < text.index(") partitioner (")


def test_front_unpack_sim_harness_carries_the_unpacker() -> None:
    text = generate_scan_composition_sim_sv(_front_unpacked_composition())
    unpack_block = text.split("dau_row_unpack front_unpack (")[1].split(");")[0]
    assert ".input_valid(scan_valid)," in unpack_block
    assert ".output_valid(feed_valid)," in unpack_block
    bcast_block = text.split("dau_stream_broadcast #(")[1].split(");")[0]
    assert ".input_valid(feed_valid)," in bcast_block
    assert "assign front_unpack_status_ready = 1'b1;" in text


def test_front_unpack_absent_stays_byte_identical() -> None:
    """The front-unpack slot defaults to ``None``; every existing golden must
    still match byte-for-byte (the additive change never touches the
    front-unpack-less emission)."""
    assert generate_scan_composition_top_sv(_bar_noc_composition(), platform_id="PRB1") == (_FIXTURES / "bar_noc_4.v").read_text()
    assert generate_scan_composition_top_sv(_sorted_scan_composition(), platform_id="PRB1") == (_FIXTURES / "sorted_scan.v").read_text()
    assert generate_scan_composition_sim_sv(_bar_noc_composition()) == (_FIXTURES / "bar_noc_4_sim.v").read_text()


def _front_gearbox_composition() -> ScanComposition:
    """A wide reader geared into whole three-word records before dispatch."""
    return ScanComposition(
        name="geared",
        module_name="dau_mm_geared_job",
        lanes=tuple(Lane(cores=(CoreInstance(module="dau_int32_temporal_hero"),), count_port="record_count") for _ in range(8)),
        partitioner=CoreInstance(module="dau_key_mask_dispatcher"),
        front_gearbox=CoreInstance(module="dau_record_gearbox"),
        data_width=512,
        input_row_bytes=24,
    )


def test_front_gearbox_wires_wide_reader_to_whole_record_dispatcher() -> None:
    text = generate_scan_composition_top_sv(_front_gearbox_composition(), platform_id="PRB1")

    assert "    wire geared_valid;\n    wire geared_ready;\n    wire [191:0] geared_data;\n    wire geared_last;\n" in text
    gearbox_block = text.split("dau_record_gearbox #(")[1].split(");")[0]
    assert ".IN_WIDTH(512)" in gearbox_block
    assert ".RECORD_WORDS(3)" in gearbox_block
    assert ".cfg_input_records(input_length_bytes / 32'd24)," in gearbox_block
    assert ".input_valid(scan_valid)," in gearbox_block
    assert ".input_ready(scan_ready)," in gearbox_block
    assert ".input_data(scan_data)," in gearbox_block
    assert ".input_last(scan_last)," in gearbox_block
    assert ".output_valid(geared_valid)," in gearbox_block
    assert ".output_ready(geared_ready)," in gearbox_block
    assert ".output_data(geared_data)," in gearbox_block
    assert ".output_last(geared_last)," in gearbox_block

    dispatcher_block = text.split(") partitioner (")[1].split(");")[0]
    assert ".input_valid(geared_valid)," in dispatcher_block
    assert ".input_ready(geared_ready)," in dispatcher_block
    assert ".input_data(geared_data)," in dispatcher_block
    assert ".input_last(geared_last)," in dispatcher_block
    assert text.index("dau_axi_burst_reader") < text.index("dau_record_gearbox #(") < text.index(") partitioner (")


def test_front_gearbox_status_is_latched_and_folded_into_job_error() -> None:
    text = generate_scan_composition_top_sv(_front_gearbox_composition(), platform_id="PRB1")

    assert "assign front_gearbox_status_ready = 1'b1;" in text
    assert "    reg front_gearbox_error;\n    reg [7:0] front_gearbox_error_code;\n" in text
    assert (
        "            if (front_gearbox_status_valid && front_gearbox_status_error) begin\n"
        "                front_gearbox_error <= 1'b1;\n"
        "                front_gearbox_error_code <= front_gearbox_status_error_code;\n"
        "            end\n"
    ) in text
    assert "                front_gearbox_error <= 1'b0;\n" not in text
    assert "            front_gearbox_error <= 1'b0;\n" in text
    assert (
        "            if (reader_error) begin\n"
        "                job_error = 1'b1;\n"
        "                job_error_code = reader_error_code;\n"
        "            end else if (front_gearbox_error) begin\n"
        "                job_error = 1'b1;\n"
        "                job_error_code = front_gearbox_error_code;\n"
        "            end else if (writer_error_0) begin\n"
    ) in text


def test_front_gearbox_shape_refusals() -> None:
    lanes = tuple(Lane(cores=(CoreInstance(module="dau_int32_temporal_hero"),), count_port="record_count") for _ in range(8))
    gearbox = CoreInstance(module="dau_record_gearbox")
    dispatcher = CoreInstance(module="dau_key_mask_dispatcher")

    with pytest.raises(ValidationError, match="front_gearbox requires data_width > 64"):
        ScanComposition(
            name="bad",
            module_name="dau_bad",
            lanes=lanes,
            partitioner=dispatcher,
            front_gearbox=gearbox,
            input_row_bytes=24,
        )
    with pytest.raises(ValidationError, match="front_gearbox requires a shared partitioner"):
        ScanComposition(
            name="bad",
            module_name="dau_bad",
            lanes=lanes,
            front_gearbox=gearbox,
            data_width=512,
            input_row_bytes=24,
        )
    with pytest.raises(ValidationError, match="mutually exclusive"):
        ScanComposition(
            name="bad",
            module_name="dau_bad",
            lanes=lanes,
            partitioner=dispatcher,
            front_unpack=CoreInstance(module="dau_row_unpack"),
            front_gearbox=gearbox,
            data_width=512,
            input_row_bytes=24,
        )


_CONFORMING_CORE = """
module lane_sink (
    input  wire logic        clk,
    input  wire logic        rst,
    input  wire logic [31:0] cfg_thing,
    input  wire logic        input_valid,
    output logic             input_ready,
    input  wire logic [63:0] input_data,
    input  wire logic        input_last,
    output logic             output_valid,
    input  wire logic        output_ready,
    output logic [63:0]      output_data,
    output logic             output_last,
    output logic             status_valid,
    input  wire logic        status_ready,
    output logic             status_error,
    output logic [7:0]       status_error_code,
    output logic [63:0]      row_count
);
endmodule
"""


def _lane_sink_composition(config: dict[str, str]) -> ScanComposition:
    return ScanComposition(
        name="introspected",
        module_name="dau_introspected_job",
        lanes=(Lane(cores=(CoreInstance(module="lane_sink", config=config),), count_port="row_count"),),
    )


def test_sources_arm_interface_validation(tmp_path: Path) -> None:
    source = tmp_path / "lane_sink.sv"
    source.write_text(_CONFORMING_CORE)
    text = generate_scan_composition_top_sv(_lane_sink_composition({"cfg_thing": "32'd7"}), sources=(source,), platform_id="PRB1")
    assert "lane_sink sink_0 (" in text
    assert ".cfg_thing(32'd7)," in text


def test_sources_reject_a_config_binding_typo(tmp_path: Path) -> None:
    source = tmp_path / "lane_sink.sv"
    source.write_text(_CONFORMING_CORE)
    with pytest.raises(ScanCompositionError, match=r"config binding 'cfg_thingz' is not an input port \(cfg ports: cfg_thing\)"):
        generate_scan_composition_top_sv(_lane_sink_composition({"cfg_thingz": "32'd7"}), sources=(source,), platform_id="PRB1")


def test_sources_reject_a_missing_module(tmp_path: Path) -> None:
    source = tmp_path / "lane_sink.sv"
    source.write_text(_CONFORMING_CORE)
    composition = _lane_sink_composition({}).model_copy(update={"partitioner": CoreInstance(module="dau_absent_partitioner")})
    with pytest.raises(ScanCompositionError, match="dau_absent_partitioner.*not found"):
        generate_scan_composition_top_sv(composition, sources=(source,), platform_id="PRB1")


def test_sim_generator_arms_the_same_interface_validation(tmp_path: Path) -> None:
    source = tmp_path / "lane_sink.sv"
    source.write_text(_CONFORMING_CORE)
    text = generate_scan_composition_sim_sv(_lane_sink_composition({"cfg_thing": "32'd7"}), sources=(source,))
    assert "lane_sink sink_0 (" in text
    with pytest.raises(ScanCompositionError, match=r"config binding 'cfg_thingz' is not an input port"):
        generate_scan_composition_sim_sv(_lane_sink_composition({"cfg_thingz": "32'd7"}), sources=(source,))


def test_sources_validate_chain_stages(tmp_path: Path) -> None:
    """Chain stages arm the same slang interface validation as terminal
    cores (contract conformance, config-binding names) but need no count
    port."""
    source = tmp_path / "lane_sink.sv"
    source.write_text(_CONFORMING_CORE)
    chained = _lane_sink_composition({}).model_copy(
        update={
            "lanes": (
                Lane(
                    cores=(
                        CoreInstance(module="lane_sink", config={"cfg_thing": "32'd1"}),
                        CoreInstance(module="lane_sink"),
                    ),
                    count_port="row_count",
                ),
            )
        }
    )
    text = generate_scan_composition_top_sv(chained, sources=(source,), platform_id="PRB1")
    assert "lane_sink chain_0_0 (" in text

    with pytest.raises(ScanCompositionError, match=r"config binding 'cfg_typo' is not an input port"):
        generate_scan_composition_top_sv(
            chained.model_copy(
                update={
                    "lanes": (
                        Lane(
                            cores=(
                                CoreInstance(module="lane_sink", config={"cfg_typo": "32'd1"}),
                                CoreInstance(module="lane_sink"),
                            ),
                            count_port="row_count",
                        ),
                    )
                }
            ),
            sources=(source,),
            platform_id="PRB1",
        )

    with pytest.raises(ScanCompositionError, match="dau_absent_stage.*not found"):
        generate_scan_composition_top_sv(
            chained.model_copy(
                update={
                    "lanes": (
                        Lane(
                            cores=(
                                CoreInstance(module="dau_absent_stage"),
                                CoreInstance(module="lane_sink"),
                            ),
                            count_port="row_count",
                        ),
                    )
                }
            ),
            sources=(source,),
            platform_id="PRB1",
        )


def test_sources_reject_a_missing_count_port(tmp_path: Path) -> None:
    source = tmp_path / "lane_sink.sv"
    source.write_text(_CONFORMING_CORE)
    composition = _lane_sink_composition({}).model_copy(update={"lanes": (Lane(cores=(CoreInstance(module="lane_sink"),), count_port="bar_count"),)})
    with pytest.raises(ScanCompositionError, match="missing declared count port 'bar_count'"):
        generate_scan_composition_top_sv(composition, sources=(source,), platform_id="PRB1")


def test_sources_validate_the_front_unpacker(tmp_path: Path) -> None:
    """The front unpacker arms the same slang interface validation as the
    other stream cores (contract conformance, config-binding names) but,
    like a partition filter, needs no count port."""
    source = tmp_path / "lane_sink.sv"
    source.write_text(_CONFORMING_CORE)
    composition = _lane_sink_composition({}).model_copy(update={"front_unpack": CoreInstance(module="lane_sink", config={"cfg_thing": "32'd1"})})
    text = generate_scan_composition_top_sv(composition, sources=(source,), platform_id="PRB1")
    assert "lane_sink front_unpack (" in text

    with pytest.raises(ScanCompositionError, match=r"config binding 'cfg_typo' is not an input port"):
        generate_scan_composition_top_sv(
            composition.model_copy(update={"front_unpack": CoreInstance(module="lane_sink", config={"cfg_typo": "32'd1"})}),
            sources=(source,),
            platform_id="PRB1",
        )
    with pytest.raises(ScanCompositionError, match="dau_absent_unpacker.*not found"):
        generate_scan_composition_top_sv(
            composition.model_copy(update={"front_unpack": CoreInstance(module="dau_absent_unpacker")}), sources=(source,), platform_id="PRB1"
        )


def test_wide_data_width_splits_the_m_axi_into_wide_read_and_narrow_write() -> None:
    """A dispatch-shaped quad scan at data_width=512 emits a wide read-only
    M_AXI_R (the burst reader) + the narrow write-only M_AXI_W (64-bit record
    writers), the reader/dispatcher widened, the write path untouched."""
    comp = ScanComposition(
        name="wide",
        module_name="dau_mm_wide_job",
        lanes=tuple(Lane(cores=(CoreInstance(module="dau_field_sum_aggregation"),), count_port="agg_count") for _ in range(4)),
        partitioner=CoreInstance(module="dau_key_mask_dispatcher", params={"IN_WIDTH": 512}),
        data_width=512,
    )
    sv = generate_scan_composition_top_sv(comp, platform_id="PRB1")
    assert "M_AXI_R ARADDR" in sv and "M_AXI_W AWADDR" in sv
    assert "input wire [511:0] m_axi_r_rdata" in sv  # wide read
    assert "output wire [63:0] m_axi_w_wdata" in sv  # narrow write (records stay 64-bit)
    assert ".DATA_WIDTH(512)" in sv and ".IN_WIDTH(512)" in sv
    assert ".m_axi_araddr(m_axi_r_araddr)" in sv and ".m_axi_awaddr(m_axi_w_awaddr)" in sv
    assert "wire [511:0] scan_data;" in sv
    # the single shared M_AXI is gone
    assert "input wire [63:0] m_axi_rdata," not in sv


def _wide_lane_composition() -> ScanComposition:
    return ScanComposition(
        name="wide-lane",
        module_name="dau_mm_wide_lane_job",
        lanes=(
            Lane(
                cores=(
                    CoreInstance(module="dau_wide_row_predicate_filter", params={"SLOTS": 4}),
                    CoreInstance(module="dau_int32_wide_row_transform", params={"SLOTS": 4}),
                    CoreInstance(module="dau_int32_wide_row_projection", params={"SLOTS": 4}),
                ),
                count_port="record_count",
            ),
        ),
        data_width=512,
        wide_lane=True,
    )


def test_wide_lane_taps_the_wide_reader_directly() -> None:
    """A wide lane consumes whole reader beats through every chain stage,
    then emits standard 64-bit records to the unchanged writer."""
    sv = generate_scan_composition_top_sv(_wide_lane_composition(), platform_id="PRB1")

    assert "    assign filt_out_valid_0 = scan_valid;\n" in sv
    assert "    assign scan_ready = filt_out_ready_0;\n" in sv
    assert "    assign filt_out_data_0 = scan_data;\n" in sv
    assert "    assign filt_out_last_0 = scan_last;\n" in sv
    assert "    assign filt_status_valid_0 = 1'b0;\n" in sv
    assert "    assign filt_status_ready_0 = 1'b0;\n" in sv
    assert "    assign filt_status_error_0 = 1'b0;\n" in sv
    assert "    assign filt_status_error_code_0 = 8'd0;\n" in sv
    assert "dau_stream_broadcast" not in sv
    assert " partitioner (" not in sv
    assert "bcast_" not in sv
    assert "part_out_" not in sv

    assert "wire [511:0] filt_out_data_0;" in sv
    assert "wire [511:0] chain0_out_data_0;" in sv
    assert "wire [511:0] chain1_out_data_0;" in sv
    assert "wire [63:0] sink_out_data_0;" in sv
    assert "wire [63:0] wr_wdata_0;" in sv
    assert sv.count(".SLOTS(4)") == 3

    assert "M_AXI_R ARADDR" in sv and "M_AXI_W AWADDR" in sv
    assert "input wire [511:0] m_axi_r_rdata" in sv
    assert "output wire [63:0] m_axi_w_wdata" in sv
    assert ".DATA_WIDTH(512)" in sv
    assert "ASSOCIATED_BUSIF S_AXI:M_AXI_R:M_AXI_W" in sv
    assert "wire length_ok = (input_length_bytes != 32'd0) && (input_length_bytes[5:0] == 6'd0);" in sv


def test_several_wide_lanes_share_the_beat_through_the_broadcast() -> None:
    """Wide lanes behind one reader: the broadcast fans the whole 512-bit
    beat out, and each lane taps its own output of it."""
    lane = _wide_lane_composition().lanes[0]
    composition = ScanComposition(name="wide-lanes", module_name="dau_mm_wide_lanes_job", lanes=(lane, lane), data_width=512, wide_lane=True)

    sv = generate_scan_composition_top_sv(composition, platform_id="PRB1")

    assert "dau_stream_broadcast #(\n        .NUM_OUTPUTS(2),\n        .DATA_WIDTH(512)\n    ) broadcast (" in sv
    assert "wire [511:0] bcast_data;" in sv
    assert ".input_valid(scan_valid)" in sv and ".input_ready(scan_ready)" in sv
    for i in (0, 1):
        assert f"    assign filt_out_valid_{i} = bcast_valid[{i}];\n" in sv
        assert f"    assign bcast_ready[{i}] = filt_out_ready_{i};\n" in sv
        assert f"    assign filt_out_data_{i} = bcast_data;\n" in sv
        assert f"wire [511:0] filt_out_data_{i};" in sv
    assert "assign scan_ready = filt_out_ready_0;" not in sv


def test_wide_lanes_take_no_lane_partition() -> None:
    lane = _wide_lane_composition().lanes[0]
    partitioned = lane.model_copy(update={"cores": (CoreInstance(module="dau_pair_key_filter", lane_partition=True), *lane.cores)})
    with pytest.raises(ValidationError, match="wide_lane.*lane partition"):
        ScanComposition(name="bad", module_name="dau_bad", lanes=(lane, partitioned), data_width=512, wide_lane=True)


def test_wide_lane_rejects_a_shared_partitioner() -> None:
    composition = _wide_lane_composition().model_dump()
    composition["partitioner"] = CoreInstance(module="dau_key_mask_dispatcher")
    with pytest.raises(ValidationError, match="wide_lane.*shared partitioner"):
        ScanComposition.model_validate(composition)


def test_a_packed_front_feeds_a_wide_lane_only_at_matching_widths() -> None:
    """The packed feed and the wide lane compose, but only coherently.

    This pair was mutually exclusive until the unpacker could emit more than
    one quad row per beat: a wide lane read whole quad rows straight from the
    reader and so burned 16 DDR bytes per row. Packed it moves 8, which is
    what puts the next SLOTS doubling under the DDR ceiling.

    Two widths are in play and conflating them is the hazard. ``data_width``
    is the READ -- SLOTS packed 64-bit rows per beat -- while the lane sees
    the front's OUT_WIDTH, SLOTS whole 128-bit quad rows.
    """
    base = _wide_lane_composition().model_dump()

    # a 64-bit front emits at most one quad row and cannot feed a wide lane
    narrow = dict(base, front_unpack=CoreInstance(module="dau_row_unpack", params={"OUT_WIDTH": 64}))
    with pytest.raises(ValidationError, match="emits at most one"):
        ScanComposition.model_validate(narrow)

    # and the read width must be the PACKED one, not the quad-row one
    slots = base["data_width"] // 128
    mismatched = dict(base, front_unpack=CoreInstance(module="dau_row_unpack", params={"OUT_WIDTH": slots * 128}))
    with pytest.raises(ValidationError, match="reads SLOTS packed 64-bit rows"):
        ScanComposition.model_validate(mismatched)

    coherent = dict(mismatched, data_width=slots * 64)
    assert ScanComposition.model_validate(coherent).front_unpack is not None


def test_wide_lane_rejects_a_narrow_data_width() -> None:
    with pytest.raises(ValidationError, match="wide_lane data_width.*128, 256, 512"):
        ScanComposition(
            name="bad",
            module_name="dau_bad",
            lanes=(Lane(cores=(CoreInstance(module="dau_int32_wide_row_projection"),), count_port="record_count"),),
            data_width=64,
            wide_lane=True,
        )


def test_wide_data_width_needs_a_dispatcher_not_a_broadcast() -> None:
    """The broadcast shape is 64-bit only — a wide data_width with no shared
    partitioner is rejected (every lane would see every row)."""
    with pytest.raises(ValidationError, match="broadcast is 64-bit only"):
        ScanComposition(
            name="bad",
            module_name="dau_bad",
            lanes=tuple(Lane(cores=(CoreInstance(module="dau_field_sum_aggregation"),), count_port="agg_count") for _ in range(4)),
            data_width=256,
        )


def test_wide_packed_reader_is_a_named_followup() -> None:
    """A front unpacker (packed reader) with data_width > 64 is refused with
    the follow-up note (wide packed reads need the row-unpack widening)."""
    with pytest.raises(ValidationError, match="wide packed reads.*is a follow-up"):
        ScanComposition(
            name="bad",
            module_name="dau_bad",
            lanes=(Lane(cores=(CoreInstance(module="dau_field_sum_aggregation"),), count_port="agg_count"),),
            front_unpack=CoreInstance(module="dau_row_unpack", params={"OUT_WIDTH": 128}),
            partitioner=CoreInstance(module="dau_key_mask_dispatcher", params={"IN_WIDTH": 128}),
            data_width=256,
        )


def test_fused_chain_drains_mid_stage_close_outs_and_latches_their_errors() -> None:
    """The fused-chain protocol: a chain stage marked ``closes_out`` is a
    terminal-shaped core fused mid-lane (as-of join, grouped aggregator).
    Its status is accepted unconditionally so the lane still presents ONE
    close-out (the terminal's), while its errors latch into a per-lane
    register that overrides the lane status and clears per job."""
    composition = ScanComposition(
        name="fused",
        module_name="dau_mm_fused_job",
        lanes=(
            Lane(
                cores=(
                    CoreInstance(module="dau_asof_backward", closes_out=True),
                    CoreInstance(module="dau_time_bucket_key"),
                    CoreInstance(module="dau_grouped_field_aggregation", closes_out=True),
                    CoreInstance(module="dau_rolling_moments"),
                ),
                count_port="moment_count",
            ),
        ),
    )
    sv = generate_scan_composition_top_sv(composition, platform_id="PRB1")

    # the closing stages accept their own status the cycle it appears
    assert "assign chain0_status_ready_0 = 1'b1;" in sv
    assert "assign chain2_status_ready_0 = 1'b1;" in sv
    # the silent stage keeps the ordinary upstream-first gating
    assert "assign chain1_status_ready_0 = unit_status_ready_0 && chain1_status_valid_0;" in sv
    # errors latch, override the lane status, and clear per job (multi-job safe)
    assert "reg fused_err_0;" in sv and "reg [7:0] fused_err_code_0;" in sv
    # a drained status lives for ONE cycle, so capture must outrank the
    # per-job clear: an error coinciding with job_start would otherwise be
    # lost and the corrupt job would report clean
    capture = (
        "end else if (!fused_err_0 && ((chain0_status_valid_0 && chain0_status_error_0) || (chain2_status_valid_0 && chain2_status_error_0))) begin"
    )
    assert capture in sv
    assert sv.index(capture) < sv.index("end else if (job_start) begin"), "the per-job clear must not outrank error capture"
    assert "if (chain0_status_valid_0 && chain0_status_error_0) begin" in sv
    assert "else if (chain2_status_valid_0 && chain2_status_error_0) begin" in sv
    assert "assign unit_status_valid_0 = fused_err_0 || fused_empty_close_0 || (sink_status_valid_0 || chain1_status_valid_0);" in sv
    # an all-miss upstream stage produces no rows, so nothing downstream ever
    # sees output_last: its own close-out is the lane's only end-of-batch
    # evidence and must reach the writer instead of being drained away
    assert "reg saw_out_0_0;" in sv and "reg empty_close_0_0;" in sv
    assert "wire fused_empty_close_0 = empty_close_0_0 || empty_close_0_2;" in sv
    assert "assign unit_status_error_0 = fused_err_0 ? 1'b1 : (chain1_status_valid_0 ? chain1_status_error_0 : sink_status_error_0);" in sv
    # the terminal still closes the lane out
    assert "assign sink_status_ready_0 = unit_status_ready_0 && !chain1_status_valid_0;" in sv


def test_a_chain_without_closing_stages_is_byte_identical() -> None:
    """The protocol is opt-in per stage: a chain of silent stages emits
    exactly what it did before the field existed (the goldens prove the
    same thing; this pins the intent)."""
    silent = ScanComposition(
        name="plain",
        module_name="dau_mm_plain_job",
        lanes=(
            Lane(
                cores=(
                    CoreInstance(module="dau_row_predicate_filter"),
                    CoreInstance(module="dau_row_map_alu"),
                    CoreInstance(module="dau_field_sum_aggregation"),
                ),
                count_port="aggregated_count",
            ),
        ),
    )
    sv = generate_scan_composition_top_sv(silent, platform_id="PRB1")
    assert "fused_err_0" not in sv
    assert "assign chain0_status_ready_0 = unit_status_ready_0 && chain0_status_valid_0;" in sv


def test_the_length_gate_follows_the_head_record_size() -> None:
    """A fused chain whose head reads a 24-byte record was rejecting an
    ODD number of perfectly good records, because the gate assumed the
    16-byte quad row. The gate now takes the largest power of two
    dividing the declared record size; a length on that grid that still
    tears a record is the head core's ERR_STREAM job."""
    for row_bytes, grid in ((16, 16), (24, 8), (8, 8), (32, 32)):
        composition = ScanComposition(
            name="gate",
            module_name="dau_mm_gate_job",
            input_row_bytes=row_bytes,
            lanes=(Lane(cores=(CoreInstance(module="dau_field_sum_aggregation"),), count_port="aggregated_count"),),
        )
        sv = generate_scan_composition_top_sv(composition, platform_id="PRB1")
        bits = grid.bit_length() - 1
        assert f"input_length_bytes[{bits - 1}:0] == {bits}'d0" in sv, f"{row_bytes}B record wants a {grid}B grid"

    with pytest.raises(ScanCompositionError, match="positive multiple of 8"):
        generate_scan_composition_top_sv(
            ScanComposition(
                name="bad",
                module_name="m",
                input_row_bytes=12,
                lanes=(Lane(cores=(CoreInstance(module="t"),), count_port="c"),),
            ),
            platform_id="PRB1",
        )


def test_the_sim_harness_gates_job_length_exactly_as_the_shell_top_does() -> None:
    """The bench is the pre-silicon proof of the shell, so it must gate the
    job on the SAME byte grid. The sim used to hard-code `3 if front_unpack
    else 4` and read neither `input_row_bytes` nor `data_width`, which at
    32-byte records ACCEPTED a torn-record length the top rejects and at the
    geared 24-byte record rejected whole-record jobs the top takes."""
    for row_bytes in (8, 16, 24, 32, 64):
        for unpack in (None, CoreInstance(module="dau_row_unpack")):
            composition = ScanComposition(
                name="gate",
                module_name="dau_mm_gate_job",
                input_row_bytes=row_bytes,
                front_unpack=unpack,
                lanes=(Lane(cores=(CoreInstance(module="dau_field_sum_aggregation"),), count_port="aggregated_count"),),
            )
            top = generate_scan_composition_top_sv(composition, platform_id="PRB1")
            sim = generate_scan_composition_sim_sv(composition)
            bits = _length_align_bits(composition)
            gate = f"input_length_bytes[{bits - 1}:0] == {bits}'d0"
            assert gate in top, f"{row_bytes}B rows, unpack={unpack is not None}: the top gate moved"
            assert gate in sim, f"{row_bytes}B rows, unpack={unpack is not None}: the sim gates on a different grid than the top"
            assert f".LENGTH_ALIGN_BITS({bits})" in top and f".LENGTH_ALIGN_BITS({bits})" in sim


def test_a_geared_record_bus_must_be_a_size_the_rtl_can_elaborate() -> None:
    """Skipping the row-width ladder for geared compositions must not admit
    record sizes the gearbox and dispatcher elaboration-guard to [1, 16]
    words: a $fatal surfaces mid-synthesis with no attribution, so the
    composition has to refuse first."""
    base = _front_gearbox_composition()
    with pytest.raises(ScanCompositionError, match="geared record bus"):
        generate_scan_composition_top_sv(base.model_copy(update={"input_row_bytes": 136}), platform_id="PRB1")  # 17 words
    # a size that is not whole words is already refused upstream, by the rule
    # that owns the invariant rather than by the record-range check
    with pytest.raises(ScanCompositionError, match="positive multiple of 8"):
        generate_scan_composition_top_sv(base.model_copy(update={"input_row_bytes": 20}), platform_id="PRB1")
    # the legal end of the range still composes
    generate_scan_composition_top_sv(base.model_copy(update={"input_row_bytes": 128}), platform_id="PRB1")


def test_the_build_specs_are_frozen() -> None:
    """A spec that can mutate after validation is a spec whose identity, and
    therefore whose cache key and staged artifacts, depend on call order.
    Freezing is what makes the hash mean something."""
    import pytest as _pytest
    from pydantic import ValidationError as _ValidationError

    from dau_build.build_spec import DauBuildSpec
    from dau_build.tests.platform_fixtures import probe_platform

    frozen = (
        CoreInstance(module="dau_core"),
        _bar_noc_composition(),
        probe_platform(),
    )
    for model in frozen:
        field = next(iter(type(model).model_fields))
        with _pytest.raises(_ValidationError, match="frozen"):
            setattr(model, field, getattr(model, field))
    assert DauBuildSpec.model_config.get("frozen") is True


def test_a_wide_job_master_can_actually_reach_its_high_address_bits() -> None:
    """AXI-Lite carries 32 bits per access, so a job master wider than 32
    bits needs a SECOND register or its top bits are unreachable — which is
    exactly why a build could only ever map the low 4 GiB of an 8 GB module.

    The narrow case must stay byte-identical: a 32-bit design's register
    block is proven silicon and must not move.
    """
    narrow = _bar_noc_composition()
    wide = narrow.model_copy(update={"addr_width": 64})

    narrow_sv = generate_scan_composition_top_sv(narrow, platform_id="PRB1")
    wide_sv = generate_scan_composition_top_sv(wide, platform_id="PRB1")

    # the narrow design decodes only the low register, exactly as before
    assert "ADDR_INPUT_ADDRESS_LOW: input_address <= write_data[31:0];" in narrow_sv
    assert "ADDR_INPUT_ADDRESS_HIGH" not in narrow_sv
    assert "OUTPUT_ADDRESS_HIGH" not in narrow_sv

    # the wide design splits the job read address across both halves
    assert "ADDR_INPUT_ADDRESS_LOW: input_address[31:0] <= write_data;" in wide_sv
    assert "ADDR_INPUT_ADDRESS_HIGH: input_address[63:32] <= write_data[31:0];" in wide_sv
    assert "ADDR_INPUT_ADDRESS_HIGH: s_axi_rdata <= input_address[63:32];" in wide_sv

    # ...and every lane's WRITE address too, or a lane could only write low
    for lane in range(len(narrow.lanes)):
        assert f"ADDR_LANE{lane}_OUTPUT_ADDRESS: lane_output_address_{lane}[31:0] <= write_data;" in wide_sv
        assert f"ADDR_LANE{lane}_OUTPUT_ADDRESS_HIGH: lane_output_address_{lane}[63:32] <= write_data[31:0];" in wide_sv
        assert f"ADDR_LANE{lane}_OUTPUT_ADDRESS_HIGH = 12'h" in wide_sv


def test_the_wide_address_registers_sit_where_dau_core_says() -> None:
    """The walker's offsets mirror `dau_core.registers`; a drift here means
    the host writes one address and the design decodes another."""
    registers = pytest.importorskip("dau_core.registers")

    from dau_build.scan_composition import RegisterLayout

    regs = RegisterLayout()
    assert regs.input_address_high == int(registers.RegisterOffset.INPUT_ADDRESS_HIGH)
    assert regs.lane_output_address_high == int(registers.NocLaneRegisterOffset.OUTPUT_ADDRESS_HIGH)
    # and the lane high register stays inside the lane stride
    assert regs.lane_output_address_high < regs.lane_stride


def test_a_wide_lane_behind_a_packed_front_reads_the_UNPACKED_stream() -> None:
    """The lane must consume the unpacker's output, not the reader's.

    Validation allowing the pair is not the same as wiring it. The generator
    fed every wide lane from ``scan_*`` at ``data_width``, which behind a
    packed front is the PACKED read -- half the width, and packed rows where
    the lane expects quad rows. The emitted Verilog looked entirely
    reasonable; the cores carried the right SLOTS and the nets were simply
    the wrong width and the wrong source. The unpacker also drives
    ``scan_ready``, so the lane driving it as well was a second driver.
    """
    base = _wide_lane_composition().model_dump()
    slots = base["data_width"] // 128
    composition = ScanComposition.model_validate(
        dict(
            base,
            data_width=slots * 64,
            front_unpack=CoreInstance(
                module="dau_row_unpack",
                config=dict(_FRONT_UNPACK_CONFIG),
                params={"OUT_WIDTH": slots * 128},
            ),
        )
    )
    sv = generate_scan_composition_top_sv(composition, platform_id="PRB2")
    assert f"wire [{slots * 128 - 1}:0] feed_data;" in sv
    assert f"wire [{slots * 128 - 1}:0] filt_out_data_0;" in sv, "the lane net must be the UNPACKED width"
    assert "assign filt_out_data_0 = feed_data;" in sv, "the lane must read the unpacker, not the reader"
    assert "assign feed_ready = filt_out_ready_0;" in sv
    assert "assign scan_ready = filt_out_ready_0;" not in sv, "the unpacker already drives scan_ready"


def _handle_table_composition() -> ScanComposition:
    """The bar-noc shape with a four-slot handle table: the job's input
    address becomes a generation-checked identity instead of a raw register."""
    return _bar_noc_composition().model_copy(update={"name": "handle-table-scan", "handle_table_capacity": 4})


def test_no_handle_table_is_the_default_and_leaves_the_top_untouched() -> None:
    """The table is a safety layer over a residency path already proven on
    silicon, so it is opt-in and its absence must cost nothing: a
    composition that declares no capacity emits the same bytes it did before
    the table existed (the goldens above pin that), keeps the raw-address
    reader wiring, and mentions the table nowhere."""
    text = generate_scan_composition_top_sv(_bar_noc_composition(), platform_id="PRB1")
    assert "wire unit_start = job_start && length_ok;" in text
    assert ".read_address(input_address)," in text
    assert "handle" not in text
    assert "dau_shell_handle_table" not in text


def test_handle_table_top_matches_golden() -> None:
    """Byte-identity golden for the handle-table shape, table module
    included: the emitted file carries both the top and the table it
    instantiates, so no caller has to know to add a second source."""
    assert generate_scan_composition_top_sv(_handle_table_composition(), platform_id="PRB1") == (_FIXTURES / "handle_table_scan.v").read_text()


def test_a_handle_table_replaces_the_raw_job_address() -> None:
    """The whole point of the wiring: with a table the reader's address is
    the RESOLVED base, and the units start when the table answers rather
    than when the host writes JOB_CONTROL."""
    text = generate_scan_composition_top_sv(_handle_table_composition(), platform_id="PRB1")
    assert "wire unit_start = handle_go;" in text
    assert ".read_address(handle_resolved_base)," in text
    assert ".resolve_id(job_handle_id)," in text
    assert ".resolve_generation(job_handle_generation)," in text
    # the length the job asks for is bounds-checked against the grant, so an
    # over-long read cannot walk off the end of the allocation
    assert ".resolve_length(input_length_bytes)," in text
    # a resolve in flight is the job being busy, and a refused handle closes
    # the job out instead of leaving the host polling a job that never ran
    assert "wire job_busy = reader_busy || handle_pending || " in text
    assert "wire job_done = length_fail || handle_fail || (!handle_pending && reader_done && " in text
    assert "job_error_code = handle_fail_code;" in text
    # INPUT_ADDRESS survives so the register map does not shift, but nothing
    # reads it: a raw address is what the table exists to take away
    assert "ADDR_INPUT_ADDRESS_LOW: s_axi_rdata <= input_address[31:0];" in text
    assert "read_address(input_address)" not in text


def test_the_handle_aperture_sits_between_the_capability_and_lane_blocks() -> None:
    """Adding the table must not move an offset a host already decodes, so it
    lands above the capability block (which ends at 0x0D0) and below the lane
    block at 0x100. It stays clear of the 0x090-0x0A0 gap, which a static
    composed-pipeline shell already spends on its filter/map configuration."""
    text = generate_scan_composition_top_sv(_handle_table_composition(), platform_id="PRB1")
    assert "localparam [11:0] ADDR_HANDLE_INDEX = 12'h0D4;" in text
    assert "localparam [11:0] ADDR_HANDLE_BASE_LOW = 12'h0D8;" in text
    assert "localparam [11:0] ADDR_HANDLE_LENGTH = 12'h0E0;" in text
    assert "localparam [11:0] ADDR_HANDLE_GENERATION = 12'h0E4;" in text
    assert "localparam [11:0] ADDR_HANDLE_CONTROL = 12'h0E8;" in text
    assert "localparam [11:0] ADDR_JOB_HANDLE_ID = 12'h0EC;" in text
    assert "localparam [11:0] ADDR_JOB_HANDLE_GENERATION = 12'h0F0;" in text
    # nothing the pipeline shell decodes is in the aperture
    assert "12'h090" not in text
    # the job and lane blocks are exactly where they were
    assert "localparam [11:0] ADDR_INPUT_ADDRESS_LOW = 12'h058;" in text
    assert "localparam [11:0] ADDR_LANE0_OUTPUT_ADDRESS = 12'h100;" in text


def test_a_wide_address_reaches_the_handle_table_high_half() -> None:
    """AXI-Lite carries 32 bits per access, so a 64-bit base needs its own
    high-half register or every allocation a host could name would sit below
    4 GiB -- the same trap the job address already had."""
    composition = _handle_table_composition().model_copy(update={"addr_width": 64})
    text = generate_scan_composition_top_sv(composition, platform_id="PRB1")
    assert "localparam [11:0] ADDR_HANDLE_BASE_HIGH = 12'h0DC;" in text
    assert "ADDR_HANDLE_BASE_LOW: handle_base[31:0] <= write_data;" in text
    assert "ADDR_HANDLE_BASE_HIGH: handle_base[63:32] <= write_data[31:0];" in text
    assert "ADDR_HANDLE_BASE_HIGH: s_axi_rdata <= handle_base[63:32];" in text
    assert "        .ADDR_WIDTH(64)\n    ) handle_table (" in text


def test_install_and_free_are_pulses_not_levels() -> None:
    """A CONTROL write commits one operation. Held as a level, an install
    would reprogram the slot on every subsequent cycle -- including after
    the host had moved the staging registers on to the next allocation."""
    text = generate_scan_composition_top_sv(_handle_table_composition(), platform_id="PRB1")
    assert "            handle_install <= 1'b0;\n            handle_free <= 1'b0;\n" in text
    assert "ADDR_HANDLE_CONTROL: begin\n                        handle_install <= write_data[0];\n" in text


def test_the_handle_table_module_is_emitted_beside_the_top() -> None:
    text = generate_scan_composition_top_sv(_handle_table_composition(), platform_id="PRB1")
    assert "module dau_shell_handle_table #(" in text
    assert "    parameter integer CAPACITY = 4,\n" in text
    assert "    parameter integer INDEX_WIDTH = 2,\n" in text
    # plain Verilog on both sides of the file: a block-design module
    # reference rejects a SystemVerilog top, and the table rides in the same
    # file as the top that instantiates it
    assert "logic " not in text
    assert text.count("`default_nettype none") == 1
    assert text.rstrip().endswith("`default_nettype wire")


def test_the_handle_table_index_width_covers_the_capacity() -> None:
    """A capacity that is not a power of two still needs enough index bits,
    and a one-slot table still needs one bit (a zero-width part select is
    not representable)."""
    assert handle_table_index_width(1) == 1
    assert handle_table_index_width(2) == 1
    assert handle_table_index_width(3) == 2
    assert handle_table_index_width(5) == 3
    assert handle_table_index_width(256) == 8


def test_an_out_of_range_id_cannot_index_past_the_table() -> None:
    """At a capacity that is not a power of two an out-of-range id still
    fits the index width. The range check refuses the request either way,
    but the array read has to stay in bounds or the resolved base is x."""
    table = generate_shell_handle_table_v(capacity=5)
    assert "wire resolve_in_range = resolve_id < ID_LIMIT;" in table
    assert "wire [INDEX_WIDTH-1:0] resolve_slot = resolve_in_range ? resolve_id[INDEX_WIDTH-1:0] : {INDEX_WIDTH{1'b0}};" in table
    assert "wire [INDEX_WIDTH-1:0] program_slot = program_in_range ? program_index[INDEX_WIDTH-1:0] : {INDEX_WIDTH{1'b0}};" in table


def test_the_fault_codes_are_distinct_and_clear_of_the_core_space() -> None:
    """A refusal has to say WHICH refusal: a stale handle and a job that
    over-reads its grant are different host bugs. The codes sit beside the
    shell's own 0xFE at the top of the space, where core codes -- allocated
    from the bottom -- cannot reach them."""
    codes = {HANDLE_FAULT_BAD_ID, HANDLE_FAULT_STALE, HANDLE_FAULT_OUT_OF_BOUNDS}
    assert len(codes) == 3
    assert 0xFE not in codes
    assert all(code > 0xF0 for code in codes)
    table = generate_shell_handle_table_v(capacity=4)
    assert f"localparam [7:0] FAULT_BAD_ID = 8'h{HANDLE_FAULT_BAD_ID:02X};" in table
    assert f"localparam [7:0] FAULT_STALE = 8'h{HANDLE_FAULT_STALE:02X};" in table
    assert f"localparam [7:0] FAULT_OUT_OF_BOUNDS = 8'h{HANDLE_FAULT_OUT_OF_BOUNDS:02X};" in table


def test_a_freed_slot_is_refused_by_liveness_not_only_by_generation() -> None:
    """The host allocator refuses a freed handle on LIVENESS (its live
    record is gone) and a recycled one on the generation. Mirroring only the
    generation would leave a freed-but-not-yet-reallocated slot resolving
    happily, which is the same silent wrong answer one step earlier."""
    table = generate_shell_handle_table_v(capacity=4)
    assert "end else if (!entry_live[resolve_slot]) begin" in table
    assert "end else if (entry_generation[resolve_slot] != resolve_generation) begin" in table
    # free outranks install so the collision is never a latch race
    assert "if (program_free) begin\n                entry_live[program_slot] <= 1'b0;\n            end else if (program_install) begin" in table


def test_the_handle_table_capacity_is_planned_and_refused() -> None:
    """Capacity is a planning-time number: a composition asking for more
    slots than the shape supports is a composition error, not a synthesis
    surprise."""
    # model_copy skips validation, so the generator has to re-check or an
    # over-capacity copy would emit an array the part cannot hold
    with pytest.raises(ScanCompositionError, match="handle_table_capacity must be between 0"):
        generate_scan_composition_top_sv(
            _bar_noc_composition().model_copy(update={"handle_table_capacity": MAX_HANDLE_TABLE_CAPACITY + 1}), platform_id="PRB1"
        )
    with pytest.raises(ValidationError, match="handle_table_capacity must be between 0"):
        ScanComposition(
            name="bad",
            module_name="dau_bad_job",
            lanes=(Lane(cores=(CoreInstance(module="dau_bar_aggregation"),), count_port="bar_count"),),
            handle_table_capacity=-1,
        )
    with pytest.raises(ScanCompositionError, match="capacity must be between 1"):
        generate_shell_handle_table_v(capacity=0)
    with pytest.raises(ScanCompositionError, match="addr_width must be at least 32"):
        generate_shell_handle_table_v(capacity=4, addr_width=16)


def test_the_sim_harness_surfaces_the_handle_table_as_ports() -> None:
    """The harness has no register aperture, so the programming and
    job-handle registers become testbench-driven ports -- the same treatment
    LOAD_PHASE gets -- and the same resolution logic runs behind them."""
    text = generate_scan_composition_sim_sv(_handle_table_composition())
    assert "    input wire handle_install,\n" in text
    assert "    input wire handle_free,\n" in text
    assert "    input wire [31:0] job_handle_id,\n" in text
    assert "    input wire [31:0] job_handle_generation,\n" in text
    assert "wire unit_start = handle_go;" in text
    assert ".read_address(handle_resolved_base)," in text
    assert "module dau_shell_handle_table #(" in text
    # the table's own resolve_request still comes off the harness start
    assert ".resolve_request(start && length_ok)," in text


def test_core_instance_maps_are_read_only() -> None:
    """The walker emits HDL from a core's config and params; a caller that
    mutates them after validation must not change what is generated."""
    core = CoreInstance(module="m", config={"cfg_x": "8'd1"}, params={"WIDTH": 8})
    with pytest.raises(TypeError):
        core.config["cfg_x"] = "8'd2"  # ty: ignore[invalid-assignment]
    with pytest.raises(TypeError):
        core.params["WIDTH"] = 16  # ty: ignore[invalid-assignment]
    assert core.model_dump()["params"] == {"WIDTH": 8}


def _two_query_composition(**fields) -> ScanComposition:
    """Two wide lanes for two queries behind one packed front: a filtered
    sum and a kept-groups sum. The filter constant, the sink's 64-bit
    threshold and the front's first field width are config registers."""
    return ScanComposition(
        name="two-queries",
        module_name="dau_mm_two_query_job",
        front_unpack=CoreInstance(
            module="dau_row_unpack",
            config={"cfg_field0_width": "6'd16", "cfg_bypass": "1'b0"},
            params={"OUT_WIDTH": 1024},
            config_registers={"cfg_field0_width": 0x400},
        ),
        lanes=(
            Lane(
                cores=(
                    CoreInstance(
                        module="dau_wide_row_predicate_filter",
                        config={"cfg_op0": "3'd6", "cfg_constant0": "32'd8766"},
                        params={"SLOTS": 8},
                        config_registers={"cfg_constant0": 0x404},
                    ),
                    CoreInstance(module="dau_wide_field_sum_aggregation", config={"cfg_field_mask": "4'b0010"}, params={"SLOTS": 8}),
                ),
                count_port="record_count",
            ),
            Lane(
                cores=(
                    CoreInstance(
                        module="dau_wide_grouped_field_sum_aggregation",
                        config={"cfg_keep_constant": "64'd300"},
                        params={"SLOTS": 8},
                        config_registers={"cfg_keep_constant": 0x408},
                    ),
                ),
                count_port="record_count",
            ),
        ),
        data_width=512,
        wide_lane=True,
        **fields,
    )


def test_a_config_register_replaces_the_literal_and_resets_to_it() -> None:
    sv = generate_scan_composition_top_sv(_two_query_composition(), platform_id="PRB2")

    # the port binds to its register; a port without one keeps its literal
    assert "        .cfg_constant0(chain_0_0_cfg_constant0),\n" in sv
    assert "        .cfg_op0(3'd6),\n" in sv
    assert "        .cfg_field0_width(front_unpack_cfg_field0_width),\n" in sv
    assert "        .cfg_keep_constant(sink_1_cfg_keep_constant),\n" in sv
    assert "    reg [31:0] chain_0_0_cfg_constant0;\n" in sv
    assert "    reg [5:0] front_unpack_cfg_field0_width;\n" in sv
    assert "    reg [63:0] sink_1_cfg_keep_constant;\n" in sv
    assert "            chain_0_0_cfg_constant0 <= 32'd8766;\n" in sv
    assert "            sink_1_cfg_keep_constant <= 64'd300;\n" in sv
    # one word a register, two for the 64-bit one, each readable
    assert "                    12'h400: front_unpack_cfg_field0_width[5:0] <= write_data[5:0];\n" in sv
    assert "                    12'h404: chain_0_0_cfg_constant0[31:0] <= write_data[31:0];\n" in sv
    assert "                    12'h408: sink_1_cfg_keep_constant[31:0] <= write_data[31:0];\n" in sv
    assert "                    12'h40C: sink_1_cfg_keep_constant[63:32] <= write_data[31:0];\n" in sv
    assert "                    12'h40C: s_axi_rdata <= sink_1_cfg_keep_constant[63:32];" in sv
    assert "                    12'h400: s_axi_rdata <= {26'd0, front_unpack_cfg_field0_width[5:0]};" in sv
    assert "lane_enable" not in sv


def test_a_composition_without_config_registers_emits_as_before() -> None:
    plain = _two_query_composition()
    assert plain.front_unpack is not None
    stripped = plain.model_copy(
        update={
            "front_unpack": plain.front_unpack.model_copy(update={"config_registers": {}}),
            "lanes": tuple(
                lane.model_copy(update={"cores": tuple(core.model_copy(update={"config_registers": {}}) for core in lane.cores)})
                for lane in plain.lanes
            ),
        }
    )
    sv = generate_scan_composition_top_sv(stripped, platform_id="PRB2")

    assert "        .cfg_constant0(32'd8766),\n" in sv
    assert "12'h400" not in sv and "reg [31:0] chain_0_0" not in sv


def test_lane_enable_gates_a_lane_out_of_the_job() -> None:
    sv = generate_scan_composition_top_sv(_two_query_composition(lane_enable=True), platform_id="PRB2")

    assert "    localparam [11:0] ADDR_LANE_ENABLE = 12'h088;\n" in sv
    assert "    reg [1:0] lane_enable;\n" in sv
    # every lane runs until a host says otherwise
    assert "            lane_enable <= {2{1'b1}};\n" in sv
    assert "                    ADDR_LANE_ENABLE: lane_enable <= write_data[1:0];\n" in sv
    assert "                    ADDR_LANE_ENABLE: s_axi_rdata <= {30'd0, lane_enable};" in sv
    for i in (0, 1):
        # a disabled lane takes no rows and does not stall the broadcast
        assert f"    assign filt_out_valid_{i} = bcast_valid[{i}] && lane_enable[{i}];\n" in sv
        assert f"    assign bcast_ready[{i}] = filt_out_ready_{i} || !lane_enable[{i}];\n" in sv
        # its writer is not started, is not waited for, and reports no error
        assert f"        .start(unit_start && lane_enable[{i}]),\n" in sv
        assert f"            end else if (writer_error_{i} && lane_enable[{i}]) begin\n" in sv
    assert "(reader_done && (writer_done_0 || !lane_enable[0]) && (writer_done_1 || !lane_enable[1]))" in sv


def _two_query_membership_composition(*, bypass: str = "load_phase", **fields) -> ScanComposition:
    """The two-query composition with a third lane behind a membership
    filter. The front passes the lane's LOAD image in bypass."""
    plain = _two_query_composition(**fields)
    assert plain.front_unpack is not None
    member = Lane(
        cores=(
            CoreInstance(
                module="dau_wide_key_membership_filter",
                config={"cfg_load": "load_phase", "cfg_mode": "1'b0", "cfg_kind": "2'd1"},
                params={"SLOTS": 8, "KEY_SPACE": 4096},
            ),
            CoreInstance(module="dau_wide_field_sum_aggregation", config={"cfg_field_mask": "4'b0010"}, params={"SLOTS": 8}),
        ),
        count_port="record_count",
    )
    front = plain.front_unpack.model_copy(update={"config": {**plain.front_unpack.config, "cfg_bypass": bypass}})
    return ScanComposition.model_validate(
        {**{name: getattr(plain, name) for name in type(plain).model_fields}, "front_unpack": front, "lanes": (*plain.lanes, member)}
    )


def test_a_load_image_passes_a_bypassing_front_to_the_one_lane_that_loads() -> None:
    """The phase register drives the front's bypass and the load core's
    select. The lanes that load nothing are legal beside it because each has
    an enable, which a LOAD job clears."""
    sv = generate_scan_composition_top_sv(_two_query_membership_composition(lane_enable=True), platform_id="PRB2")

    assert "    reg load_phase;\n" in sv
    assert "        .cfg_bypass(load_phase),\n" in sv.split("dau_row_unpack")[1].split(");")[0]
    assert "        .cfg_load(load_phase),\n" in sv.split("dau_wide_key_membership_filter")[1].split(");")[0]

    with pytest.raises(ValueError, match="at a chain stage of EVERY lane"):
        _two_query_membership_composition()
    with pytest.raises(ValueError, match="front unpacker must bind cfg_bypass to 'load_phase'"):
        _two_query_membership_composition(bypass="1'b0", lane_enable=True)
    plain = _two_query_composition()
    assert plain.front_unpack is not None
    stray = plain.front_unpack.model_copy(update={"config": {**plain.front_unpack.config, "cfg_bypass": "load_phase"}})
    with pytest.raises(ScanCompositionError, match="but no lane loads an image"):
        generate_scan_composition_top_sv(plain.model_copy(update={"front_unpack": stray}), platform_id="PRB2")


def test_lane_enable_gates_a_single_wide_lane_and_a_partitioned_lane() -> None:
    single = _two_query_composition(lane_enable=True)
    single = single.model_copy(update={"lanes": single.lanes[:1]})
    sv = generate_scan_composition_top_sv(single, platform_id="PRB2")
    assert "    assign filt_out_valid_0 = feed_valid && lane_enable[0];\n" in sv
    assert "    assign feed_ready = filt_out_ready_0 || !lane_enable[0];\n" in sv

    sv = generate_scan_composition_top_sv(_chained_composition().model_copy(update={"lane_enable": True}), platform_id="PRB1")
    assert "    wire partition_ready_0;\n    assign bcast_ready[0] = partition_ready_0 || !lane_enable[0];\n" in sv
    assert "        .input_valid(bcast_valid[0] && lane_enable[0]),\n        .input_ready(partition_ready_0),\n" in sv
    assert "    assign bcast_ready[1] = filt_out_ready_1 || !lane_enable[1];\n" in sv


def test_config_register_and_lane_enable_refusals() -> None:
    def with_register(port: str, offset: int, config: dict[str, str] | None = None) -> ScanComposition:
        plain = _two_query_composition()
        sink = plain.lanes[1].cores[0]
        sink = sink.model_copy(update={"config_registers": {port: offset}, **({"config": config} if config else {})})
        return plain.model_copy(update={"lanes": (plain.lanes[0], Lane(cores=(sink,), count_port="record_count"))})

    for composition, message in (
        (with_register("cfg_missing", 0x408), "names no config port"),
        (with_register("cfg_keep_constant", 0x408, {"cfg_keep_constant": "threshold"}), "resets to a sized literal"),
        (with_register("cfg_keep_constant", 0x40A), "must be word-aligned"),
        (with_register("cfg_keep_constant", 0x120), "must be word-aligned between the lane block's end"),
        (with_register("cfg_keep_constant", 0xFBC), "must be word-aligned"),
        (with_register("cfg_keep_constant", 0x400), "both decode 0x400"),
    ):
        with pytest.raises(ScanCompositionError, match=message):
            generate_scan_composition_top_sv(composition, platform_id="PRB2")
    with pytest.raises(ScanCompositionError, match="lane_enable needs the broadcast"):
        generate_scan_composition_top_sv(_sorted_scan_composition().model_copy(update={"lane_enable": True}), platform_id="PRB1")
    narrow = _bar_noc_composition()
    with pytest.raises(ScanCompositionError, match="33 lanes do not fit"):
        generate_scan_composition_top_sv(narrow.model_copy(update={"lanes": narrow.lanes[:1] * 33, "lane_enable": True}), platform_id="PRB1")
    with pytest.raises(ScanCompositionError, match="has no register aperture"):
        generate_scan_composition_sim_sv(narrow.model_copy(update={"lane_enable": True}))
