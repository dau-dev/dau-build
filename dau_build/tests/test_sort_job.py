"""The sort job top: the engine on both memory masters at the feed width,
behind the stream-job register window, with the job's three handles resolved
before the engine starts."""

from __future__ import annotations

import re

import pytest
from pydantic import ValidationError

from dau_build.scan_composition import RegisterLayout, _m_axi_write_ports_sv
from dau_build.sort_job import SORT_FAULT_MEMORY, SortJob, SortRegisterLayout, generate_sort_job_top_sv


def _job(**overrides) -> SortJob:
    return SortJob.model_validate({"name": "sort", "module_name": "dau_mm_sort_job", "run_rows": 4096, "fan_in": 64, **overrides})


def test_the_engine_owns_both_masters_at_the_feed_width() -> None:
    top = generate_sort_job_top_sv(_job(data_width=256, build_id=0x1234), platform_id="DPV2")

    assert "module dau_mm_sort_job #(" in top
    assert "parameter [31:0] LANE_COUNT = 32'd0," in top, "a sort design has no lanes to advertise"
    assert "parameter [63:0] BUILD_ID = 64'h0000000000001234" in top
    # one read and one write interface, both a beat of two rows wide
    assert top.count("XIL_INTERFACENAME M_AXI_R, PROTOCOL AXI4, DATA_WIDTH 256") == 1
    assert top.count("XIL_INTERFACENAME M_AXI_W, PROTOCOL AXI4, DATA_WIDTH 256") == 1
    assert "input wire [255:0] m_axi_r_rdata" in top and "output wire [255:0] m_axi_w_wdata" in top
    assert "output wire [31:0] m_axi_w_wstrb" in top
    engine = top[top.index("dau_sort_engine #(") : top.index(") engine (")]
    assert re.findall(r"\.(\w+)\((\d+)\)", engine) == [("ADDR_WIDTH", "32"), ("DATA_WIDTH", "256"), ("CAPACITY", "4096"), ("FAN_IN", "64")]
    # the handle table is emitted with the top, sized as asked
    assert "module dau_shell_handle_table #(" in top and "parameter integer CAPACITY = 4," in top


def test_the_sort_registers_sit_clear_of_a_scan_tops() -> None:
    top = generate_sort_job_top_sv(_job(), platform_id="DPV2")
    regs, sort = RegisterLayout(), SortRegisterLayout()

    for name, offset in (
        ("JOB_CONTROL", regs.job_control),
        ("INPUT_LENGTH_LOW", regs.input_length_low),
        ("JOB_HANDLE_ID", regs.job_handle_id),
        ("SORT_REGION_A_HANDLE_ID", sort.region_a_handle_id),
        ("SORT_REGION_B_HANDLE_GENERATION", sort.region_b_handle_generation),
        ("SORT_RESULT", sort.result),
        ("RESULT_LENGTH_LOW", sort.result_length_low),
    ):
        assert f"localparam [11:0] ADDR_{name} = 12'h{offset:03X};" in top
    # above every lane block a scan top could decode, below the debug taps
    lanes_end = regs.lane_register(47, regs.lane_output_address_high)
    block = (
        sort.region_a_handle_id,
        sort.region_a_handle_generation,
        sort.region_b_handle_id,
        sort.region_b_handle_generation,
        sort.result,
        sort.run_rows,
        sort.fan_in,
    )
    assert all(lanes_end < offset < 0xFC0 for offset in block) and len(set(block)) == len(block)
    assert "ADDR_SORT_RUN_ROWS: s_axi_rdata <= 32'd4096;" in top and "ADDR_SORT_FAN_IN: s_axi_rdata <= 32'd64;" in top


def test_a_refused_handle_never_starts_the_engine() -> None:
    top = generate_sort_job_top_sv(_job(), platform_id="DPV2")

    # the engine's start is raised in one place: after the third handle answers
    assert top.count("engine_start <= 1'b1;") == 1
    resolved = top[top.index("end else if (handle_pending && handle_resolve_done) begin") : top.index("dau_sort_engine #(")]
    assert resolved.index("if (handle_resolve_fault) begin") < resolved.index("engine_start <= 1'b1;")
    # a region is checked for the rows rounded up to a beat, the table for the rows
    assert "wire [31:0] region_length_bytes = (input_length_bytes + 32'd63) & ~32'd63;" in top
    assert f"job_error_code = 8'h{SORT_FAULT_MEMORY:02X};" in top
    # a refusal leaves the step it stopped on where the host can read it:
    # only a new job moves it
    assert "ADDR_SORT_RESULT: s_axi_rdata <= {14'd0, resolve_step, engine_passes, 7'd0, result_in_region_b};" in top
    refusal = resolved[resolved.index("if (handle_resolve_fault) begin") : resolved.index("end else if (resolve_step == RESOLVE_TABLE)")]
    assert "resolve_step" not in refusal


def test_a_64_bit_master_gets_the_high_half_of_a_handles_base() -> None:
    narrow = generate_sort_job_top_sv(_job(), platform_id="DPV2")
    wide = generate_sort_job_top_sv(_job(addr_width=64), platform_id="DPV2")

    assert "ADDR_HANDLE_BASE_HIGH" not in narrow
    assert "ADDR_HANDLE_BASE_HIGH: handle_base[63:32] <= s_axi_wdata[31:0];" in wide
    assert "output wire [63:0] m_axi_r_araddr" in wide and "reg [63:0] table_base;" in wide


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"run_rows": 3000}, "run_rows must be a power of two"),
        ({"run_rows": 2, "data_width": 512}, "at least a beat of rows"),
        ({"fan_in": 12}, "fan_in must be a power of two"),
        ({"fan_in": 1}, "fan_in must be a power of two"),
        ({"handle_table_capacity": 2}, "names three handles"),
    ],
)
def test_a_shape_the_engine_cannot_be_built_at_is_refused(overrides, message) -> None:
    with pytest.raises(ValidationError, match=message):
        _job(**overrides)


def test_the_record_writers_ports_stay_64_bits_unless_told() -> None:
    ports = _m_axi_write_ports_sv(iface="M_AXI_W", prefix="m_axi_w_", addr_width=32, burst_beats=16, declare_iface=True)
    assert "DATA_WIDTH 64" in ports and "output wire [63:0] m_axi_w_wdata" in ports and "output wire [7:0] m_axi_w_wstrb" in ports
