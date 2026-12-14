"""Bench for a branched lane in the generated scan-composition sim harness:
one lane splits to a sink and to a trunk that splits again, beside a linear
lane, over the test-only offset core and the behavioral doubles in
``tests/sv/scan_sim``. Every sink must land every row, offset by the cores
on its path, in its own window."""

from pathlib import Path
from shutil import which

import cocotb
import pytest
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge
from cocotb_tools.runner import get_runner

from dau_build.scan_composition import CoreInstance, Lane, ScanComposition, generate_scan_composition_sim_sv

_SCAN_SIM_SV = Path(__file__).resolve().parent / "sv" / "scan_sim"
_MASK64 = (1 << 64) - 1

_ROWS = [7, 21, 1 << 40, 3, 9, 2, 100, (1 << 64) - 5]
_INPUT_WORD = 16
# per window: where its records land and the offset its path adds
_WINDOW_WORDS = (128, 256, 384, 512)
_WINDOW_OFFSETS = (1, 10 + 100, 10 + 1000, 7)


def _offset(offset: int) -> CoreInstance:
    return CoreInstance(module="dau_test_offset_core", config={"cfg_offset": f"64'd{offset}"})


def _sink(offset: int) -> Lane:
    return Lane(cores=(_offset(offset),), count_port="row_count")


def _bench_composition() -> ScanComposition:
    tree = Lane(cores=(), branches=(_sink(1), Lane(cores=(_offset(10),), branches=(_sink(100), _sink(1000)))))
    return ScanComposition(name="branched-bench", module_name="dau_branched_bench_job", burst_beats=16, lanes=(tree, _sink(7)))


async def _bd_write(dut, index: int, value: int):
    dut.bd_write.value = 1
    dut.bd_index.value = index
    dut.bd_wdata.value = value
    await RisingEdge(dut.clk)
    dut.bd_write.value = 0


async def _bd_read(dut, index: int) -> int:
    dut.bd_index.value = index
    await RisingEdge(dut.clk)
    return int(dut.bd_rdata.value)


@cocotb.test()
async def every_sink_lands_every_row_in_its_own_window(dut):
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start(start_high=False))
    dut.rst.value = 1
    dut.start.value = 0
    dut.bd_write.value = 0
    for _ in range(5):
        await RisingEdge(dut.clk)
    dut.rst.value = 0
    await RisingEdge(dut.clk)
    for j, row in enumerate(_ROWS):
        await _bd_write(dut, _INPUT_WORD + j, row)

    for job in range(2):  # a second job proves the splits rearm
        dut.input_address.value = _INPUT_WORD * 8
        dut.input_length_bytes.value = len(_ROWS) * 8
        dut.lane_output_address.value = sum((words * 8) << (32 * window) for window, words in enumerate(_WINDOW_WORDS))
        dut.start.value = 1
        await RisingEdge(dut.clk)
        dut.start.value = 0
        for _ in range(5000):
            await RisingEdge(dut.clk)
            if dut.done.value:
                break
        else:
            raise AssertionError(f"job {job} did not reach done")
        assert dut.error.value == 0, f"unexpected error {int(dut.error_code.value):#x}"
        lengths = int(dut.lane_result_length_bytes.value)
        counts = int(dut.lane_count.value)
        for window, (base, offset) in enumerate(zip(_WINDOW_WORDS, _WINDOW_OFFSETS, strict=True)):
            assert (lengths >> (32 * window)) & 0xFFFFFFFF == len(_ROWS) * 8, f"window {window} result length"
            assert (counts >> (64 * window)) & _MASK64 == len(_ROWS), f"window {window} row count"
            for j, row in enumerate(_ROWS):
                got = await _bd_read(dut, base + j)
                assert got == (row + offset) & _MASK64, f"window {window} row {j}: {got:#x}"


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_branched_scan_sim_bench(tmp_path: Path):
    harness = generate_scan_composition_sim_sv(
        _bench_composition(),
        module_name="dau_branched_bench_sim",
        mem_words=4096,
        sources=(_SCAN_SIM_SV / "dau_test_offset_core.sv",),
    )
    top = tmp_path / "dau_branched_bench_sim.v"
    top.write_text(harness)

    runner = get_runner("verilator")
    build_dir = tmp_path / "sim_build"
    # a trunk stage is a chain stage: its counter is left unconnected, as a
    # fused chain stage's is
    runner.build(
        sources=[top, *sorted(_SCAN_SIM_SV.glob("*.sv"))],
        hdl_toplevel="dau_branched_bench_sim",
        always=True,
        build_dir=build_dir,
        build_args=["-Wno-PINMISSING"],
    )
    runner.test(hdl_toplevel="dau_branched_bench_sim", test_module="dau_build.tests.test_branched_scan_sim", build_dir=build_dir)
