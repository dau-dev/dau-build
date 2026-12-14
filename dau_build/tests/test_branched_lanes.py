from __future__ import annotations

import re

import pytest
from pydantic import ValidationError

from dau_build.scan_composition import CoreInstance, Lane, ScanComposition, generate_scan_composition_sim_sv, generate_scan_composition_top_sv


def _offset(offset: int) -> CoreInstance:
    return CoreInstance(module="dau_test_offset_core", config={"cfg_offset": f"64'd{offset}"})


def _sink(offset: int) -> Lane:
    return Lane(cores=(_offset(offset),), count_port="row_count")


def _tree() -> Lane:
    """lane input -> {+1, +10 -> {+100, +1000}}"""
    return Lane(cores=(), branches=(_sink(1), Lane(cores=(_offset(10),), branches=(_sink(100), _sink(1000)))))


def _composition(**fields) -> ScanComposition:
    """A branched lane beside a linear one, so window and lane numbers part."""
    return ScanComposition(name="branched", module_name="dau_branched_job", lanes=(_tree(), _sink(7)), **fields)


def test_each_sink_gets_a_writer_and_a_lane_block_numbered_lane_by_lane() -> None:
    sv = generate_scan_composition_top_sv(_composition(), platform_id="SIM")
    assert "parameter [31:0] LANE_COUNT = 32'd4," in sv
    assert ".NUM_INPUTS(4)," in sv
    assert len(re.findall(r"dau_axi_record_writer #\(", sv)) == 4
    for window in range(4):
        assert f"localparam [11:0] ADDR_LANE{window}_OUTPUT_ADDRESS" in sv
    # the scan broadcast still fans to the two lanes, not to the windows
    assert ".NUM_OUTPUTS(2)" in sv
    # window 3 is lane 1's, which taps the scan broadcast's second port
    assert "assign filt_out_valid_3 = bcast_valid[1];" in sv
    assert "assign filt_out_valid_n0 = bcast_valid[0];" in sv


def test_a_split_broadcasts_its_trunk_to_each_branch() -> None:
    sv = generate_scan_composition_top_sv(_composition(), platform_id="SIM")
    # the root split has no trunk; the nested one runs its trunk first
    assert "dau_stream_broadcast #(\n        .NUM_OUTPUTS(2)\n    ) split_0 (" in sv
    assert ".input_valid(filt_out_valid_n0)," in sv
    assert "dau_test_offset_core trunk_n1_0 (" in sv
    assert ".input_valid(chain0_out_valid_n1)," in sv
    # windows read their port of the split above them
    assert "assign filt_out_valid_0 = split_valid_0[0];" in sv
    assert "assign split_ready_0[1] = filt_out_ready_n1;" in sv
    assert "assign filt_out_valid_1 = split_valid_1[0];" in sv
    assert "assign filt_out_valid_2 = split_valid_1[1];" in sv


def test_a_trunk_status_is_drained_latched_and_reaches_every_sink_below_it() -> None:
    sv = generate_scan_composition_top_sv(_composition(), platform_id="SIM")
    assert "assign chain0_status_ready_n1 = 1'b1;" in sv
    capture = "end else if (!split_err_1 && ((chain0_status_valid_n1 && chain0_status_error_n1))) begin"
    assert capture in sv
    assert sv.index(capture) < sv.index("split_err_1 <= 1'b0;\n            split_err_code_1 <= 8'd0;\n        end\n    end")
    assert "wire split_close_1 = empty_close_n1_chain0;" in sv
    # a split with no trunk and an unfiltered front raises nothing
    assert "wire split_err_0 = 1'b0;" in sv
    # a sink below both splits sees both, the root first
    assert "assign filt_status_valid_2 = split_err_0 || split_err_1 || split_close_0 || split_close_1;" in sv
    assert "assign filt_status_error_code_2 = split_err_0 ? split_err_code_0 : split_err_1 ? split_err_code_1 : 8'd0;" in sv
    # and its glue takes that status ahead of its own sink's
    assert "assign unit_status_valid_2 = sink_status_valid_2 || filt_status_valid_2;" in sv


def test_a_dispatched_root_drains_the_dispatchers_lane_status() -> None:
    composition = ScanComposition(
        name="dispatched",
        module_name="dau_dispatched_job",
        lanes=(_tree(), _tree()),
        partitioner=CoreInstance(module="dau_key_mask_dispatcher"),
    )
    sv = generate_scan_composition_top_sv(composition, platform_id="SIM")
    assert "assign part_status_ready[1] = filt_status_ready_n2;" in sv
    assert "assign filt_status_ready_n2 = 1'b1;" in sv
    # a lane the dispatcher sends nothing closes every sink of its tree
    assert "wire split_close_2 = empty_close_n2_filt;" in sv
    assert "parameter [31:0] LANE_COUNT = 32'd6," in sv


def test_a_linear_composition_emits_no_split() -> None:
    sv = generate_scan_composition_top_sv(ScanComposition(name="linear", module_name="m", lanes=(_sink(1), _sink(2))), platform_id="SIM")
    assert "split_" not in sv and "_n0" not in sv


@pytest.mark.parametrize(
    ("lane", "fields", "match"),
    [
        (Lane(cores=(_offset(1),), branches=(_sink(2),)), {}, "at least two branches"),
        (Lane(cores=(), branches=(_sink(1), Lane(cores=(), branches=(_sink(2), _sink(3))))), {}, "trunk of its own"),
        (Lane(cores=(), branches=(_sink(1), Lane(cores=(_offset(2),)))), {}, "names its count port"),
        (Lane(cores=(_offset(1),), count_port="row_count", branches=(_sink(2), _sink(3))), {}, "names no count port"),
        (
            Lane(
                cores=(),
                branches=(_sink(1), Lane(cores=(_offset(2).model_copy(update={"lane_partition": True}), _offset(3)), count_port="row_count")),
            ),
            {},
            "partition filter",
        ),
        (_tree(), {"lane_enable": True}, "lane enable"),
        (Lane(cores=(_offset(1).model_copy(update={"config": {"cfg_offset": "load_phase"}}),), branches=(_sink(2), _sink(3))), {}, "does not split"),
    ],
)
def test_shapes_a_split_cannot_take_are_refused(lane: Lane, fields: dict, match: str) -> None:
    # pydantic surfaces model_post_init errors as ValidationError
    with pytest.raises(ValidationError, match=match):
        ScanComposition(name="bad", module_name="m", lanes=(lane,), **fields)


def test_the_sim_harness_places_the_same_tree() -> None:
    sv = generate_scan_composition_sim_sv(_composition())
    assert "output wire [127:0] lane_result_length_bytes," in sv
    assert "dau_test_offset_core trunk_n1_0 (" in sv and ") split_1 (" in sv
