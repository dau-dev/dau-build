from __future__ import annotations

from pathlib import Path
from typing import Any

from dau_build.mm_shell import (
    MmDdrJobShellRequest,
    MmJobShellRequest,
    _lane_swizzle_verify_tcl,
    ddr_shell_constraints_xdc,
    gt_lane_swizzle_hook_tcl,
    mm_ddr_job_shell_project_tcl,
    mm_job_shell_project_tcl,
    shell_constraints_xdc,
    write_mm_ddr_job_shell_artifacts,
    write_mm_job_shell_artifacts,
)


def _test_platform():
    """The example board as an explicit fixture. The request never defaults a
    board, so a test that wants one says which."""
    from dau_build.tests.platform_fixtures import probe_platform

    return probe_platform()


def _request(tmp_path: Path) -> MmJobShellRequest:
    # dau-build is generic: the caller supplies HDL sources and generated
    # binding tops; this test uses its own stand-ins
    core = tmp_path / "stream_core.sv"
    core.write_text("module stream_core; endmodule\n")
    return MmJobShellRequest(
        platform=_test_platform(),
        output_root=tmp_path / "shell",
        hdl_sources=(core,),
        generated_sources=(("my_mm_top.v", "module my_mm_top; endmodule\n"),),
        top_module="my_mm_top",
    )


def _wide_tier_platform():
    from dau_build.tests.platform_fixtures import probe_platform

    # a wide-tier board stand-in: the example board with the full catalog unlocked
    return probe_platform().model_copy(update={"width_tiers": (64, 128, 256, 512)})


def test_generator_refuses_a_copied_request_outside_the_tiers(tmp_path) -> None:
    # model_copy(update=) skips validators — the tcl generator re-runs the
    # tier gate so a copied request cannot slip a refused width through
    import pytest as _pytest

    request = MmDdrJobShellRequest(
        platform=_test_platform(),
        output_root=tmp_path,
        hdl_sources=(),
        generated_sources=(("top.v", "module top; endmodule\n"),),
        top_module="top",
    )
    with _pytest.raises(ValueError, match="not a width tier"):
        mm_ddr_job_shell_project_tcl(request.model_copy(update={"data_width": 512}))


def test_request_refuses_a_width_outside_the_platform_tiers(tmp_path) -> None:
    import pytest as _pytest
    from pydantic import ValidationError

    with _pytest.raises(ValidationError, match="not a width tier of platform 'probe'"):
        MmDdrJobShellRequest(
            platform=_test_platform(),
            output_root=tmp_path,
            hdl_sources=(),
            generated_sources=(("top.v", "module top; endmodule\n"),),
            top_module="top",
            data_width=512,
        )


def test_personality_mirrors_the_proven_shell() -> None:
    # the hardware rules: 64-bit prefetchable BARs, 128K KB-scale AXI-Lite, QPLL1
    assert _test_platform().host_link.xdma_personality.params["axil_master_64bit_en"] == "true"
    assert _test_platform().host_link.xdma_personality.params["axil_master_prefetchable"] == "true"
    assert _test_platform().host_link.xdma_personality.params["xdma_pcie_prefetchable"] == "true"
    assert _test_platform().host_link.xdma_personality.params["axilite_master_scale"] == "Kilobytes"
    assert _test_platform().host_link.xdma_personality.params["axilite_master_size"] == "128"
    assert _test_platform().host_link.xdma_personality.params["plltype"] == "QPLL1"
    assert _test_platform().host_link.xdma_personality.params["pf0_device_id"] == "9034"


def test_project_tcl_embeds_personality_staging_and_hook(tmp_path: Path) -> None:
    text = mm_job_shell_project_tcl(_request(tmp_path))
    for key, value in _test_platform().host_link.xdma_personality.params.items():
        assert f"CONFIG.{key} {{{value}}}" in text
    # staging layout from the register contract
    assert "-offset 0x00000000 -range 0x00020000" in text  # input BRAM
    assert "-offset 0x00100000 -range 0x00001000" in text  # output BRAM
    assert "-offset 0x00001000 -range 0x00001000" in text  # register window
    # swizzle applied as an implementation hook, never XDC
    assert 'STEPS.OPT_DESIGN.TCL.PRE "$origin_dir/gt_lane_swizzle.tcl"' in text
    assert "lane swizzle verified" in text
    assert "DAU_MM_JOB_BUILD_OK" in text
    # the routed slack gates the OK marker: negative or unreadable is a timing failure, exit 1
    assert 'if {![string is double -strict $wns] || $wns < 0} {\n    puts "DAU_MM_JOB_BUILD_TIMING_FAILED wns=$wns"\n    exit 1\n}' in text


def test_swizzle_hook_covers_all_lanes() -> None:
    placements = _test_platform().lane_placements
    text = gt_lane_swizzle_hook_tcl(placements)
    for _lane, channel in placements:
        assert channel in text
    # the cell-count guard is the platform's lane count, not a constant
    assert f"expected {len(placements)} GTXE2_CHANNEL lane cells" in text
    assert "reset_property" in text


def test_swizzle_hook_follows_the_placement_gt_family() -> None:
    """The hook targets the GT channel family named by the placement sites
    (GTX on Kintex-7 boards), so a second platform is data, not a code path."""
    placements = tuple((lane, f"GTXE2_CHANNEL_X0Y{7 - lane}") for lane in range(8))
    text = gt_lane_swizzle_hook_tcl(placements)
    assert "REF_NAME == GTXE2_CHANNEL || ORIG_REF_NAME == GTXE2_CHANNEL" in text
    assert "expected 8 GTXE2_CHANNEL lane cells" in text
    assert "GTPE2" not in text
    verify = _lane_swizzle_verify_tcl(placements)
    assert "REF_NAME == GTXE2_CHANNEL || ORIG_REF_NAME == GTXE2_CHANNEL" in verify
    assert "GTXE2_CHANNEL_X0Y0" in verify


def test_constraints_have_no_gt_locs() -> None:
    text = shell_constraints_xdc(_test_platform())
    assert "GTXE2_CHANNEL" not in text  # swizzle lives in the hook
    assert "PACKAGE_PIN F6" in text
    assert "CFGBVS VCCO" in text
    assert "BITSTREAM.GENERAL.COMPRESS TRUE" in text


def _ddr_request(tmp_path: Path) -> MmDdrJobShellRequest:
    core = tmp_path / "stream_core.sv"
    core.write_text("module stream_core; endmodule\n")
    return MmDdrJobShellRequest(
        platform=_test_platform(),
        output_root=tmp_path / "shell",
        hdl_sources=(core,),
        generated_sources=(("my_ddr_top.v", "module my_ddr_top; endmodule\n"),),
        top_module="my_ddr_top",
    )


def test_ddr_project_tcl_embeds_mig_and_shared_memory_path(tmp_path: Path) -> None:
    text = mm_ddr_job_shell_project_tcl(_ddr_request(tmp_path))
    for key, value in _test_platform().host_link.xdma_personality.params.items():
        assert f"CONFIG.{key} {{{value}}}" in text
    # the memory controller comes from the vendored proven configuration
    assert "xilinx.com:ip:mig_7series" in text
    assert 'CONFIG.XML_INPUT_FILE "$origin_dir/probe_mig.prj"' in text
    assert "CONFIG.MIG_DONT_TOUCH_PARAM {Custom}" in text
    # proven wiring: tied-high resets, calibration LED, XADC temperature
    assert "[get_bd_pins mig_0/sys_rst] [get_bd_pins mig_0/aresetn]" in text
    assert "mig_0/init_calib_complete" in text and "LED_A4" in text
    assert "[get_bd_pins xadc_0/temp_out] [get_bd_pins mig_0/device_temp_i]" in text
    # XDMA and the job master share the controller; CDC at ui_clk
    assert "CONFIG.NUM_SI {2}" in text
    assert "[get_bd_pins mig_0/ui_clk] [get_bd_pins smc/aclk1]" in text
    # both masters see the platform's whole DDR (2 GiB on the example board) at 0x0
    assert text.count("-offset 0x00000000 -range 0x80000000") == 2
    assert "-offset 0x00001000 -range 0x00001000" in text  # register window
    assert "-offset 0x00010000 -range 0x00010000" in text  # XADC window
    assert 'STEPS.OPT_DESIGN.TCL.PRE "$origin_dir/gt_lane_swizzle.tcl"' in text
    assert "DAU_MM_JOB_BUILD_OK" in text
    # the routed slack gates the OK marker: negative or unreadable is a timing failure, exit 1
    assert 'if {![string is double -strict $wns] || $wns < 0} {\n    puts "DAU_MM_JOB_BUILD_TIMING_FAILED wns=$wns"\n    exit 1\n}' in text
    # no BRAM staging in the DDR shell
    assert "axi_bram_ctrl" not in text


def test_post_route_phys_opt_is_enabled_only_on_request(tmp_path: Path) -> None:
    line = "set_property STEPS.POST_ROUTE_PHYS_OPT_DESIGN.IS_ENABLED true [get_runs impl_1]"
    request = _ddr_request(tmp_path)
    assert line not in mm_ddr_job_shell_project_tcl(request)
    text = mm_ddr_job_shell_project_tcl(request.model_copy(update={"post_route_phys_opt": True}))
    assert f"{line}\nlaunch_runs impl_1" in text


def test_an_impl_strategy_is_set_before_the_step_overrides(tmp_path: Path) -> None:
    """A strategy resets every step property of the run, so it has to come
    before the phys_opt switch (and a lane-swizzle hook) or it erases them."""
    strategy = 'set_property strategy "Performance_ExplorePostRoutePhysOpt" [get_runs impl_1]'
    request = _ddr_request(tmp_path)
    assert "set_property strategy" not in mm_ddr_job_shell_project_tcl(request)
    text = mm_ddr_job_shell_project_tcl(
        request.model_copy(update={"impl_strategy": "Performance_ExplorePostRoutePhysOpt", "post_route_phys_opt": True})
    )
    assert text.index(strategy) < text.index("STEPS.POST_ROUTE_PHYS_OPT_DESIGN.IS_ENABLED") < text.index("launch_runs impl_1")


def test_ddr_constraints_add_sys_clk_and_calib_led_only() -> None:
    base = shell_constraints_xdc(_test_platform())
    text = ddr_shell_constraints_xdc(_test_platform())
    assert text.startswith(base)
    assert "LVDS_25" in text and "sys_clk_clk_p" in text
    assert "PACKAGE_PIN H4" in text and "LED_A4" in text
    # sys_clk placement belongs to the MIG .prj, never the XDC
    assert "PACKAGE_PIN J19" not in text and "PACKAGE_PIN H19" not in text


def test_write_ddr_artifacts_vendor_the_mig_prj(tmp_path: Path) -> None:
    request = _ddr_request(tmp_path)
    written = write_mm_ddr_job_shell_artifacts(request)
    names = sorted(path.name for path in written)
    assert names == ["build_mm_job.tcl", "constraints.xdc", "gt_lane_swizzle.tcl", "my_ddr_top.v", "probe_mig.prj"]
    assert (request.output_root / "probe_mig.prj").read_text() == request.platform.memory.mig_prj_xml
    tcl = (request.output_root / "build_mm_job.tcl").read_text()
    assert "my_ddr_top.v" in tcl
    assert "stream_core.sv" in tcl


def test_write_artifacts_emits_generated_sources_and_scripts(tmp_path: Path) -> None:
    request = _request(tmp_path)
    written = write_mm_job_shell_artifacts(request)
    names = sorted(path.name for path in written)
    assert names == ["build_mm_job.tcl", "constraints.xdc", "gt_lane_swizzle.tcl", "my_mm_top.v"]
    assert (request.output_root / "my_mm_top.v").read_text() == "module my_mm_top; endmodule\n"
    tcl = (request.output_root / "build_mm_job.tcl").read_text()
    assert "my_mm_top.v" in tcl
    assert "stream_core.sv" in tcl


def _probe_platform(**overrides):
    from dau_build.platforms import HostLink, PlatformDefinition, ResourceBudget, StorageTier, XdmaPersonality
    from dau_build.programmers import OpenFpgaLoaderProgrammer

    base: dict[str, Any] = {
        "name": "probe-k7",
        "part": "xc7k325tffg900-2",
        "budget": ResourceBudget(lut=178800, ff=382600, bram36=415, dsp=810),
        "host_link": HostLink(
            interface="pcie-xdma",
            pcie_lanes=8,
            xdma_personality=XdmaPersonality(params={"pl_link_cap_max_link_width": "X8", "axisten_freq": "125", "axi_data_width": "128_bit"}),
        ),
        "storage_tiers": (
            StorageTier(name="ddr", technology="ddr", capacity_bytes=8 << 30, access="shared", mig_prj_xml="<InputClkFreq>200</InputClkFreq>"),
        ),
        "constraints_xdc": "set_property CFGBVS GND [current_design]\n",
    }
    base.update(overrides)
    return PlatformDefinition(**base, platform_id="TEST", programmer=OpenFpgaLoaderProgrammer(), width_tiers=(64,))


def _with_xdma_params(platform, **updates):
    from dau_build.platforms import XdmaPersonality

    personality = XdmaPersonality(params={**platform.host_link.xdma_personality.params, **updates})
    host_link = platform.host_link.model_copy(update={"xdma_personality": personality})
    return platform.model_copy(update={"host_link": host_link})


def test_constraints_match_committed_goldens() -> None:
    """The emitted XDC is the platform's constraints under the generator's
    banner, byte for byte. These goldens pin the GENERATOR against the
    example board; a real board's proven XDC is pinned beside that board."""
    fixtures = Path(__file__).parent / "fixtures" / "mm_shell"
    assert shell_constraints_xdc(_test_platform()) == (fixtures / "constraints.xdc").read_text()
    assert ddr_shell_constraints_xdc(_test_platform()) == (fixtures / "constraints_ddr.xdc").read_text()


def test_swizzle_hook_matches_committed_golden() -> None:
    """The swizzle hook is a hardware-proven shape: deriving the GT channel
    family from the placement sites must not change a byte of it."""
    fixtures = Path(__file__).parent / "fixtures" / "mm_shell"
    assert gt_lane_swizzle_hook_tcl(_test_platform().lane_placements) == (fixtures / "gt_lane_swizzle.tcl").read_text()


def test_platform_threads_through_the_ddr_project(tmp_path: Path) -> None:
    """A second registered board changes the generated project through
    config data alone: part, personality, constraints, and (no) swizzle all
    come from the platform."""
    platform = _probe_platform()
    request = _ddr_request(tmp_path).model_copy(update={"platform": platform})
    text = mm_ddr_job_shell_project_tcl(request)
    assert "-part xc7k325tffg900-2" in text
    assert "CONFIG.pl_link_cap_max_link_width {X8}" in text
    assert "CONFIG.plltype" not in text  # the other board's personality is not inherited
    # no lane placements: no swizzle hook, no post-route verification
    assert "gt_lane_swizzle" not in text
    assert "lane swizzle verified" not in text
    # the staged MIG project is named after the platform and holds the tier's text
    assert 'CONFIG.XML_INPUT_FILE "$origin_dir/probe-k7_mig.prj"' in text
    written = write_mm_ddr_job_shell_artifacts(request)
    names = sorted(path.name for path in written)
    assert names == ["build_mm_job.tcl", "constraints.xdc", "my_ddr_top.v", "probe-k7_mig.prj"]
    assert (request.output_root / "probe-k7_mig.prj").read_text() == "<InputClkFreq>200</InputClkFreq>"
    constraints = (request.output_root / "constraints.xdc").read_text()
    assert constraints == "# GENERATED by dau_build.mm_shell — do not edit.\n" + platform.constraints_xdc


def test_request_part_resolves_from_the_platform(tmp_path: Path) -> None:
    core = tmp_path / "stream_core.sv"
    core.write_text("module stream_core; endmodule\n")
    common: dict[str, Any] = {
        "output_root": tmp_path / "shell",
        "hdl_sources": (core,),
        "generated_sources": (("my_mm_top.v", "module my_mm_top; endmodule\n"),),
        "top_module": "my_mm_top",
    }
    import pytest as _pytest
    from pydantic import ValidationError

    # a request without a board is REFUSED rather than resolved to one.
    # dau-build carries no board defaults: adopting one here would have
    # synthesized and priced a Kintex-7 design for an Artix silently.
    with _pytest.raises(ValidationError):
        MmJobShellRequest(**common)

    assert MmJobShellRequest(platform=_test_platform(), **common).resolved_part == "xc7k325tffg676-2"
    assert MmJobShellRequest(platform=_probe_platform(), **common).resolved_part == "xc7k325tffg900-2"
    # an explicit part override wins over the platform
    assert MmJobShellRequest(platform=_probe_platform(), part="xc7k325tffg676-1", **common).resolved_part == "xc7k325tffg676-1"
    # resolution is live: swapping the platform never leaves a stale part
    swapped = MmJobShellRequest(platform=_test_platform(), **common).model_copy(update={"platform": _probe_platform()})
    assert swapped.resolved_part == "xc7k325tffg900-2"


def test_a_shared_platform_cannot_be_tampered_through_one_request(tmp_path: Path) -> None:
    """Callers name their board, and often hand the SAME resolved object to
    several requests. Frozen means one request cannot corrupt another's."""
    import pytest as _pytest

    core = tmp_path / "stream_core.sv"
    core.write_text("module stream_core; endmodule\n")
    common: dict[str, Any] = {
        "output_root": tmp_path / "shell",
        "hdl_sources": (core,),
        "generated_sources": (("my_mm_top.v", "module my_mm_top; endmodule\n"),),
        "top_module": "my_mm_top",
    }
    platform = _test_platform()
    first = MmJobShellRequest(platform=platform, **common)
    second = MmJobShellRequest(platform=platform, **common)
    assert first.platform is second.platform
    with _pytest.raises(TypeError):
        first.platform.host_link.xdma_personality.params["plltype"] = "TAMPERED"  # ty: ignore[invalid-assignment]
    assert second.platform.host_link.xdma_personality.params["plltype"] == "QPLL1"


def test_placeholder_platform_projects_refuse_to_build(tmp_path: Path) -> None:
    """A placeholder board generates a project, but the generated script
    itself refuses to build — even a bare Vivado run fails fast."""
    platform = _probe_platform(placeholders=("host_link.xdma_personality",))
    request = _ddr_request(tmp_path).model_copy(update={"platform": platform})
    text = mm_ddr_job_shell_project_tcl(request)
    assert 'puts "DAU_MM_JOB_BUILD_FAILED placeholder-platform probe-k7: host_link.xdma_personality"' in text
    assert text.index("DAU_MM_JOB_BUILD_FAILED placeholder-platform") < text.index("create_project")
    # a measured board emits no guard
    assert "placeholder-platform" not in mm_ddr_job_shell_project_tcl(_ddr_request(tmp_path))


def test_job_clock_convert_wraps_the_bram_shell(tmp_path: Path) -> None:
    """A platform with ``job_clock_mhz`` runs the job top in its own MMCM-derived
    clock domain: the register aperture crosses inside smc_lite (NUM_CLKS 2) and
    the staging BRAMs stay on axi_aclk (the true-dual-port RAM is the crossing)."""
    platform = _with_xdma_params(_probe_platform(job_clock_mhz=125), axisten_freq="250")
    request = _request(tmp_path).model_copy(update={"platform": platform})
    text = mm_job_shell_project_tcl(request)
    # the job clock domain: MMCM from axi_aclk, synchronized reset
    assert "CONFIG.PRIM_IN_FREQ {250}" in text
    assert "CONFIG.CLKOUT1_REQUESTED_OUT_FREQ {125}" in text
    assert "connect_bd_net [get_bd_pins xdma_0/axi_aclk] [get_bd_pins job_clk/clk_in1]" in text
    assert "[get_bd_pins job_clk/locked] [get_bd_pins job_rst/dcm_locked]" in text
    # the register aperture crosses in smc_lite; the job top leaves axi_aclk
    assert "CONFIG.NUM_SI {1} CONFIG.NUM_MI {1} CONFIG.NUM_CLKS {2}" in text
    assert "connect_bd_net [get_bd_pins job_clk/clk_out1] [get_bd_pins smc_lite/aclk1] [get_bd_pins my_mm_top_0/s_axi_aclk]" in text
    assert "connect_bd_net [get_bd_pins job_rst/peripheral_aresetn] [get_bd_pins my_mm_top_0/s_axi_aresetn]" in text
    assert "[get_bd_pins dw_out/s_axi_aclk] \\" not in text  # axi_aclk net no longer reaches the top
    # the XDMA-side staging stays on axi_aclk
    assert "[get_bd_pins bram_ctrl_in/s_axi_aclk]" in text


def test_width_converters_take_the_endpoint_data_width(tmp_path: Path) -> None:
    """The staging BRAMs are 64 bits wide whatever the endpoint presents, so
    both converters step down from the personality's ``axi_data_width``."""
    platform = _with_xdma_params(_probe_platform(), axi_data_width="512_bit")
    text = mm_job_shell_project_tcl(_request(tmp_path).model_copy(update={"platform": platform}))
    assert text.count("CONFIG.SI_DATA_WIDTH {512} CONFIG.MI_DATA_WIDTH {64}") == 2
    assert "CONFIG.SI_DATA_WIDTH {128}" not in text
    import pytest as _pytest

    with _pytest.raises(ValueError, match="axi_data_width"):
        _with_xdma_params(_probe_platform(), axi_data_width="wide").host_link.xdma_personality.axi_data_bits()


def test_split_reference_clock_feeds_the_endpoint_twice(tmp_path: Path) -> None:
    """An UltraScale endpoint takes the buffer's output on ``sys_clk_gt`` and
    its ODIV2 on ``sys_clk``; a 7-series endpoint has the one ``sys_clk``."""
    single = mm_job_shell_project_tcl(_request(tmp_path).model_copy(update={"platform": _probe_platform()}))
    assert "connect_bd_net [get_bd_pins refclk_buf/IBUF_OUT] [get_bd_pins xdma_0/sys_clk]\n" in single
    assert "sys_clk_gt" not in single
    platform = _probe_platform()
    host_link = platform.host_link.model_copy(update={"split_reference_clock": True})
    split = mm_job_shell_project_tcl(_request(tmp_path).model_copy(update={"platform": platform.model_copy(update={"host_link": host_link})}))
    assert "connect_bd_net [get_bd_pins refclk_buf/IBUF_OUT] [get_bd_pins xdma_0/sys_clk_gt]\n" in split
    assert "connect_bd_net [get_bd_pins refclk_buf/IBUF_DS_ODIV2] [get_bd_pins xdma_0/sys_clk]\n" in split


def test_board_ports_follow_the_constraints(tmp_path: Path) -> None:
    """CLKREQ# and the link LED are ports only on a board whose constraints
    place them: an unplaced port is one the tools would pick a pin for."""
    bare = mm_job_shell_project_tcl(_request(tmp_path).model_copy(update={"platform": _probe_platform()}))
    assert "pcie_clkreq_l" not in bare and "LED_M2" not in bare and "clkreq_low" not in bare
    constraints = "set_property PACKAGE_PIN A1 [get_ports {pcie_clkreq_l[0]}]\nset_property PACKAGE_PIN B2 [get_ports LED_M2]\n"
    placed = mm_job_shell_project_tcl(_request(tmp_path).model_copy(update={"platform": _probe_platform(constraints_xdc=constraints)}))
    assert "set clkreq_port [create_bd_port -dir O -from 0 -to 0 pcie_clkreq_l]" in placed
    assert "connect_bd_net [get_bd_pins clkreq_low/dout] $clkreq_port" in placed
    assert "connect_bd_net [get_bd_pins xdma_0/user_lnk_up] $led_port" in placed
    led_only = mm_job_shell_project_tcl(_request(tmp_path).model_copy(update={"platform": _probe_platform(constraints_xdc="[get_ports LED_M2]\n")}))
    assert "LED_M2" in led_only and "clkreq" not in led_only


def test_job_clock_convert_wraps_the_ddr_shell(tmp_path: Path) -> None:
    """The DDR shell gains the job domain as a third smartconnect clock next
    to the memory controller's ui_clk; the XADC stays on axi_aclk."""
    platform = _with_xdma_params(_probe_platform(job_clock_mhz=125), axisten_freq="250")
    request = _ddr_request(tmp_path).model_copy(update={"platform": platform})
    text = mm_ddr_job_shell_project_tcl(request)
    assert "CONFIG.NUM_SI {2} CONFIG.NUM_MI {1} CONFIG.NUM_CLKS {3}" in text
    assert "CONFIG.NUM_SI {1} CONFIG.NUM_MI {2} CONFIG.NUM_CLKS {2}" in text
    assert "[get_bd_pins mig_0/ui_clk] [get_bd_pins smc/aclk1]" in text
    assert (
        "connect_bd_net [get_bd_pins job_clk/clk_out1] [get_bd_pins smc/aclk2] [get_bd_pins smc_lite/aclk1] [get_bd_pins my_ddr_top_0/s_axi_aclk]"
        in text
    )
    assert "connect_bd_net [get_bd_pins job_rst/peripheral_aresetn] [get_bd_pins my_ddr_top_0/s_axi_aresetn]" in text
    assert "[get_bd_pins xadc_0/s_axi_aclk]\n" in text  # XADC stays on axi_aclk
    assert "CONFIG.DCLK_FREQUENCY {250}" in text  # XADC DCLK follows the personality


def test_no_job_clock_means_no_conversion(tmp_path: Path) -> None:
    """``job_clock_mhz`` unset (the example board's default) emits no clock-domain
    machinery at all — the byte-identity goldens above pin the exact text."""
    for text in (mm_job_shell_project_tcl(_request(tmp_path)), mm_ddr_job_shell_project_tcl(_ddr_request(tmp_path))):
        assert "job_clk" not in text
        assert "job_rst" not in text
        assert "clk_wiz" not in text
        assert "proc_sys_reset" not in text


def test_personality_axi_clock_parses_axisten_freq() -> None:
    import pytest

    from dau_build.platforms import XdmaPersonality

    assert _test_platform().host_link.xdma_personality.axi_clock_mhz() == 125
    assert XdmaPersonality(params={"axisten_freq": "250"}).axi_clock_mhz() == 250
    with pytest.raises(ValueError, match="axisten_freq"):
        XdmaPersonality(params={}).axi_clock_mhz()


def test_project_tcl_matches_pre_fragment_goldens() -> None:
    """The fragment refactor (shared preamble/postamble emitters) must not
    change a byte of the generated scripts — these fixtures were captured
    from the pre-refactor monolithic templates."""
    fixtures = Path(__file__).parent / "fixtures" / "mm_shell"
    mm = MmJobShellRequest(
        platform=_test_platform(),
        output_root=Path("/work/shell"),
        hdl_sources=(Path("/src/core.sv"), Path("/src/identity.v")),
        generated_sources=(("my_top.v", "module my_top; endmodule\n"),),
        top_module="my_top",
    )
    ddr = MmDdrJobShellRequest(
        platform=_test_platform(),
        output_root=Path("/work/shell"),
        hdl_sources=(Path("/src/core.sv"),),
        generated_sources=(("my_ddr_top.v", "module my_ddr_top; endmodule\n"),),
        top_module="my_ddr_top",
    )
    assert mm_job_shell_project_tcl(mm) == (fixtures / "mm_job_project.tcl").read_text()
    assert mm_ddr_job_shell_project_tcl(ddr) == (fixtures / "mm_ddr_job_project.tcl").read_text()


def test_wide_data_width_ddr_tcl_wires_split_masters(tmp_path) -> None:
    """A data_width>64 DDR shell request emits the dual-master BD wiring:
    three smartconnect slaves (XDMA + wide M_AXI_R + narrow M_AXI_W) and an
    address-map assignment per job master space."""
    from dau_build.mm_shell import MmDdrJobShellRequest, mm_ddr_job_shell_project_tcl

    core = tmp_path / "core.sv"
    core.write_text("module core; endmodule\n")
    request = MmDdrJobShellRequest(
        output_root=tmp_path,
        hdl_sources=(core,),
        generated_sources=(("top.v", "module top; endmodule\n"),),
        top_module="top",
        platform=_wide_tier_platform(),
        data_width=512,
    )
    text = mm_ddr_job_shell_project_tcl(request)
    assert "CONFIG.NUM_SI {3}" in text
    assert "[get_bd_intf_pins top_0/M_AXI_R] [get_bd_intf_pins smc/S01_AXI]" in text
    assert "[get_bd_intf_pins top_0/M_AXI_W] [get_bd_intf_pins smc/S02_AXI]" in text
    assert "[get_bd_addr_spaces top_0/M_AXI_R]" in text and "[get_bd_addr_spaces top_0/M_AXI_W]" in text
    # the shared-master wiring is gone
    assert "[get_bd_intf_pins top_0/M_AXI]" not in text
    assert "[get_bd_addr_spaces top_0/M_AXI]" not in text


def test_a_flash_booting_platform_emits_its_spi_mcs() -> None:
    """A Kintex-7 board's resident path IS SPI flash: it never enumerates from a raw JTAG
    bitstream write. A shell build that emits only a .bit therefore produces
    nothing that board can boot, so the mcs must come out of the same build."""
    from dau_build.mm_shell import _spi_cfgmem_tcl
    from dau_build.tests.platform_fixtures import probe_platform

    spi = probe_platform().model_copy(update={"spi_boot_buswidth": 4, "spi_boot_configrate": 33})
    tcl = _spi_cfgmem_tcl(spi)
    assert "BITSTREAM.CONFIG.SPI_BUSWIDTH 4" in tcl
    assert "BITSTREAM.CONFIG.CONFIGRATE 33" in tcl
    # the bitstream must be REGENERATED after the properties are set: the
    # width is baked in at write time, so copying the run's default bit
    # would ship the tool default however the flash step is invoked
    assert tcl.index("SPI_BUSWIDTH") < tcl.index("write_bitstream") < tcl.index("write_cfgmem")
    assert "-interface SPIx4" in tcl

    # the example board declares SPIx4 too but pins no rate, so it gets the width and the
    # mcs without a CONFIGRATE line
    assert "CONFIGRATE" not in _spi_cfgmem_tcl(probe_platform())

    # a board that does NOT self-configure from flash gains nothing, and its
    # build must stay byte-identical to what it emitted before
    assert _spi_cfgmem_tcl(probe_platform().model_copy(update={"spi_boot_buswidth": None})) == ""


def test_a_header_beside_a_source_is_added_to_the_project(tmp_path: Path) -> None:
    """A core that includes a header needs that header IN the project.

    Vivado does not accept an include path alone here: it refuses with
    "Given include File ... needs to be addded to the project in order to
    use it as an RTL module" and the block design dies at create_bd_cell.
    That failure only appears in a real Vivado run, which is the far end of
    a 35-minute build, so it is pinned here instead.

    Headers are not cores and never appear in `hdl_sources`, so they are
    collected from the directories the sources come from -- the same rule
    the OOC synthesis and the verilator benches follow.
    """
    core = tmp_path / "stream_core.sv"
    core.write_text('`include "types.svh"\nmodule stream_core; endmodule\n')
    header = tmp_path / "types.svh"
    header.write_text("`define DAU_TYPE_INT32 32\n")

    request = MmJobShellRequest(
        platform=_test_platform(),
        output_root=tmp_path / "shell",
        hdl_sources=(core,),
        generated_sources=(("my_mm_top.v", "module my_mm_top; endmodule\n"),),
        top_module="my_mm_top",
    )
    write_mm_job_shell_artifacts(request)
    tcl = (request.output_root / "build_mm_job.tcl").read_text()

    assert header.as_posix() in tcl, "the header was never added to the project"
    assert f'set_property file_type "Verilog Header" [get_files "{header.as_posix()}"]' in tcl
    # global include is what makes it visible to every source in the fileset
    assert f'set_property is_global_include true [get_files "{header.as_posix()}"]' in tcl
    # and it must NOT be typed as a SystemVerilog module
    assert f'set_property file_type SystemVerilog [get_files "{header.as_posix()}"]' not in tcl


def test_ddr_shell_maps_the_platform_memory_and_needs_its_mig_project(tmp_path: Path) -> None:
    """The addressed DDR size and the vendored MIG name are the platform
    memory tier's; the request used to map a fixed 1 GiB whatever the board
    carried, and fell back to the caller's file name."""
    import pytest
    from pydantic import ValidationError

    from dau_build.mm_shell import MmDdrJobShellRequest, mm_ddr_job_shell_project_tcl

    fields = {
        "output_root": tmp_path,
        "hdl_sources": (),
        "generated_sources": (("top.v", "module top; endmodule\n"),),
        "top_module": "top",
    }
    eight_gib = _probe_platform()
    request = MmDdrJobShellRequest.model_validate({"platform": eight_gib, **fields})
    assert request.ddr_bytes == 8 << 30
    assert "-range 0x200000000 " in mm_ddr_job_shell_project_tcl(request)

    tier = eight_gib.storage_tiers[0].model_copy(update={"mig_prj_xml": None})
    with pytest.raises(ValidationError, match="carries no mig_prj_xml"):
        MmDdrJobShellRequest.model_validate({"platform": eight_gib.model_copy(update={"storage_tiers": (tier,)}), **fields})
    with pytest.raises(ValidationError, match="ddr_bytes"):
        MmDdrJobShellRequest.model_validate({"platform": eight_gib, "ddr_bytes": 1 << 30, **fields})
    # a project that keeps the XADC for itself leaves the shell's nothing to feed
    own_xadc = eight_gib.storage_tiers[0].model_copy(update={"mig_prj_xml": "<InputClkFreq>200</InputClkFreq><XADC_En>Enabled</XADC_En>"})
    with pytest.raises(ValidationError, match="XADC_En to Disabled"):
        MmDdrJobShellRequest.model_validate({"platform": eight_gib.model_copy(update={"storage_tiers": (own_xadc,)}), **fields})


def _ddr4_platform(*, calibration_led: bool = False):
    from dau_build.platforms import Ddr4Controller

    platform = _probe_platform()
    constraints = "set_property PACKAGE_PIN A1 [get_ports {ddr4_dq[0]}]\n"
    if calibration_led:
        constraints += "set_property PACKAGE_PIN B2 [get_ports LED_A4]\n"
    tier = platform.storage_tiers[0].model_copy(
        update={
            "mig_prj_xml": None,
            "capacity_bytes": 4 << 30,
            "constraints_xdc": constraints,
            "ddr4": Ddr4Controller(
                params={"C0.DDR4_MemoryPart": "EXAMPLE-PART", "C0.DDR4_InputClockPeriod": "3750"},
                tie_low_ports=("DDR4_TEN",),
            ),
        }
    )
    return platform.model_copy(update={"storage_tiers": (tier,)})


def _ddr4_request(tmp_path: Path, **platform_kwargs) -> MmDdrJobShellRequest:
    return MmDdrJobShellRequest(
        platform=_ddr4_platform(**platform_kwargs),
        output_root=tmp_path / "shell",
        hdl_sources=(),
        generated_sources=(("top.v", "module top; endmodule\n"),),
        top_module="top",
    )


def test_ddr4_tier_builds_the_ultrascale_controller(tmp_path: Path) -> None:
    """A tier with a ``ddr4`` controller needs no project file: the shell
    instantiates the DDR4 IP from the tier's parameters, resets it in its
    own clock domain, and carries no 7-series controller or XADC."""
    text = mm_ddr_job_shell_project_tcl(_ddr4_request(tmp_path))
    assert "xilinx.com:ip:ddr4 ddr4_0" in text
    assert "    CONFIG.C0.DDR4_MemoryPart {EXAMPLE-PART} \\\n    CONFIG.C0.DDR4_InputClockPeriod {3750} \\\n] $ddr4_0" in text
    assert "mig_0" not in text and "xadc_0" not in text
    # the reference clock port follows the configured controller
    assert "set_property CONFIG.FREQ_HZ {266666667} $ddr4_sys_clk" in text
    assert "set_property name ddr4 [get_bd_intf_ports C0_DDR4_0]" in text
    # active-high sys_rst tied low; aresetn from the ui_clk domain
    assert "connect_bd_net [get_bd_pins ddr4_low/dout] [get_bd_pins ddr4_0/sys_rst]" in text
    assert "connect_bd_net [get_bd_pins ddr4_0/c0_ddr4_ui_clk_sync_rst] [get_bd_pins ddr4_rst/ext_reset_in]" in text
    assert "connect_bd_net [get_bd_pins ddr4_rst/peripheral_aresetn] [get_bd_pins ddr4_0/c0_ddr4_aresetn]" in text
    assert "connect_bd_net [get_bd_pins ddr4_low/dout] [create_bd_port -dir O DDR4_TEN]" in text
    # both masters share the controller across its clock
    assert "connect_bd_intf_net [get_bd_intf_pins smc/M00_AXI] [get_bd_intf_pins ddr4_0/C0_DDR4_S_AXI]" in text
    assert "connect_bd_net [get_bd_pins ddr4_0/c0_ddr4_ui_clk] [get_bd_pins smc/aclk1]" in text
    assert text.count("-range 0x100000000 -target_address_space") == 2
    assert text.count("[get_bd_addr_segs ddr4_0/C0_DDR4_MEMORY_MAP/C0_DDR4_ADDRESS_BLOCK] -force") == 2
    # the AXI-Lite side reaches the register block alone
    assert "CONFIG.NUM_SI {1} CONFIG.NUM_MI {1}" in text
    assert "smc_lite/M01_AXI" not in text
    # no calibration LED unless the constraints place one
    assert "LED_A4" not in text
    led = mm_ddr_job_shell_project_tcl(_ddr4_request(tmp_path, calibration_led=True))
    assert "connect_bd_net [get_bd_pins ddr4_0/c0_init_calib_complete] $calib_led_port" in led


def test_ddr4_artifacts_carry_the_tier_constraints_and_no_project_file(tmp_path: Path) -> None:
    request = _ddr4_request(tmp_path)
    written = write_mm_ddr_job_shell_artifacts(request)
    assert not [path for path in written if path.suffix == ".prj"]
    assert "get_ports {ddr4_dq[0]}" in (request.output_root / "constraints.xdc").read_text()


def test_a_memory_tier_names_one_controller(tmp_path: Path) -> None:
    import pytest
    from pydantic import ValidationError

    from dau_build.platforms import Ddr4Controller, StorageTier

    with pytest.raises(ValidationError, match="carries a mig_prj_xml and a ddr4 controller: a tier has one controller"):
        StorageTier(
            name="ddr", technology="ddr", capacity_bytes=1 << 30, access="shared", mig_prj_xml="<Project/>", ddr4=Ddr4Controller(params={"a": "b"})
        )
    with pytest.raises(ValidationError, match="needs its CONFIG parameters"):
        Ddr4Controller(params={})


def _jtag_platform(**overrides):
    """A board with no PCIe endpoint and no memory controller: the host on
    the programming cable, the shared memory in block RAM."""
    from dau_build.platforms import HostLink, JtagAxiMasters, StorageTier

    fields: dict[str, Any] = {
        "host_link": HostLink(interface="jtag-axi", jtag_axi=JtagAxiMasters(clock_hz=100_000_000)),
        "storage_tiers": (StorageTier(name="mem", technology="bram", capacity_bytes=1 << 16, access="shared"),),
        "constraints_xdc": "set_property PACKAGE_PIN A1 [get_ports board_clk]\n",
    }
    return _probe_platform(**{**fields, **overrides})


def test_a_jtag_link_puts_two_masters_on_the_board_clock(tmp_path: Path) -> None:
    """The shell of a board without PCIe has no endpoint at all: a memory
    master and an AXI4-Lite register master on the board oscillator, each
    with its own address space, and a reset released after configuration."""
    text = mm_job_shell_project_tcl(_request(tmp_path).model_copy(update={"platform": _jtag_platform()}))
    assert "xdma" not in text and "pcie" not in text and "refclk_buf" not in text
    assert "set board_clk [create_bd_port -dir I -type clk -freq_hz 100000000 board_clk]" in text
    assert "set_property CONFIG.PROTOCOL {2} $jtag_reg" in text
    assert "connect_bd_net [get_bd_pins link_rst/peripheral_aresetn] [get_bd_pins jtag_mem/aresetn] [get_bd_pins jtag_reg/aresetn]" in text
    assert "connect_bd_intf_net [get_bd_intf_pins jtag_mem/M_AXI] [get_bd_intf_pins smc/S00_AXI]" in text
    assert "connect_bd_intf_net [get_bd_intf_pins jtag_reg/M_AXI] [get_bd_intf_pins smc_lite/S00_AXI]" in text
    assert "connect_bd_net [get_bd_ports board_clk] \\\n    [get_bd_pins smc/aclk] [get_bd_pins smc_lite/aclk]" in text
    assert "connect_bd_net [get_bd_pins link_rst/peripheral_aresetn] \\\n    [get_bd_pins smc/aresetn]" in text
    assert text.count("-target_address_space [get_bd_addr_spaces jtag_mem/Data]") == 2
    assert "-target_address_space [get_bd_addr_spaces jtag_reg/Data] [get_bd_addr_segs my_mm_top_0/S_AXI/*] -force" in text
    # the staging converters widen from the master's 32 bits
    assert text.count("CONFIG.SI_DATA_WIDTH {32} CONFIG.MI_DATA_WIDTH {64}") == 2


def test_a_block_ram_tier_is_the_shared_memory(tmp_path: Path) -> None:
    """A shared block RAM tier needs no controller project: the shell maps
    its capacity behind one AXI BRAM controller on the bridge's clock, so
    the memory adds no clock to the smartconnect."""
    request = _ddr_request(tmp_path).model_copy(update={"platform": _jtag_platform()})
    text = mm_ddr_job_shell_project_tcl(request)
    assert "mig_0" not in text and "ddr4_0" not in text and "xadc_0" not in text
    assert "set_property -dict [list CONFIG.DATA_WIDTH {64} CONFIG.SINGLE_PORT_BRAM {1}] $mem_ctrl" in text
    assert "connect_bd_net [get_bd_ports board_clk] [get_bd_pins mem_ctrl/s_axi_aclk]" in text
    assert "connect_bd_intf_net [get_bd_intf_pins smc/M00_AXI] [get_bd_intf_pins mem_ctrl/S_AXI]" in text
    assert "CONFIG.NUM_SI {2} CONFIG.NUM_MI {1} CONFIG.NUM_CLKS {1}" in text
    assert "smc/aclk1" not in text
    assert text.count("-range 0x00010000 -target_address_space") == 2
    assert text.count("[get_bd_addr_segs mem_ctrl/S_AXI/Mem0] -force") == 2
    assert not [path for path in write_mm_ddr_job_shell_artifacts(request) if path.suffix == ".prj"]


def test_a_converted_job_clock_is_the_block_ram_shell_s_second_clock(tmp_path: Path) -> None:
    request = _ddr_request(tmp_path).model_copy(update={"platform": _jtag_platform(job_clock_mhz=50)})
    text = mm_ddr_job_shell_project_tcl(request)
    assert "job logic runs at 50 MHz behind the JTAG's\n# 100 MHz board clock" in text
    assert "connect_bd_net [get_bd_ports board_clk] [get_bd_pins job_clk/clk_in1]" in text
    assert "CONFIG.NUM_SI {2} CONFIG.NUM_MI {1} CONFIG.NUM_CLKS {2}" in text
    assert "connect_bd_net [get_bd_pins job_clk/clk_out1] [get_bd_pins smc/aclk1] [get_bd_pins smc_lite/aclk1]" in text


def _processor_platform(**overrides):
    """A board whose host is its own processor: the processor is the
    bridge, and the shared memory is its DDR behind a slave port."""
    from dau_build.platforms import HostLink, ProcessorPort, ProcessorSystem, StorageTier

    processor = ProcessorSystem(
        vlnv="example.com:ip:soc_ps",
        params={"FABRIC_CLK0_MHZ": "100", "USE_S_AXI_MEM": "1"},
        clock_hz=100_000_000,
        clock_pin="fabric_clk0",
        reset_pin="fabric_resetn0",
        register_master="M_AXI_REG",
        register_clock_pin="m_axi_reg_aclk",
        register_base=0x4000_0000,
        external_interfaces=("DDR", "BOOT_IO"),
    )
    port = ProcessorPort(interface="S_AXI_MEM", clock_pin="s_axi_mem_aclk", segment="S_AXI_MEM/DDR_LOW")
    fields: dict[str, Any] = {
        "host_link": HostLink(interface="processor", processor=processor),
        "storage_tiers": (StorageTier(name="ps-ddr", technology="ddr", capacity_bytes=1 << 29, access="shared", processor_port=port),),
        "constraints_xdc": "",
    }
    return _probe_platform(**{**fields, **overrides})


def test_a_processor_link_is_the_bridge_and_the_memory(tmp_path: Path) -> None:
    """The processor's master port reaches the register aperture at its base,
    the job's master reaches the processor's DDR through the slave port,
    and nothing in the fabric writes memory for the host: the host keeps
    that DDR as its own."""
    request = _ddr_request(tmp_path).model_copy(update={"platform": _processor_platform()})
    text = mm_ddr_job_shell_project_tcl(request)
    assert "xdma" not in text and "mig_0" not in text and "xadc_0" not in text and "mem_ctrl" not in text
    assert "set ps_0 [create_bd_cell -type ip -vlnv example.com:ip:soc_ps ps_0]" in text
    assert "    CONFIG.FABRIC_CLK0_MHZ {100} \\\n    CONFIG.USE_S_AXI_MEM {1} \\\n] $ps_0" in text
    for interface in ("DDR", "BOOT_IO"):
        assert (
            f"make_bd_intf_pins_external [get_bd_intf_pins ps_0/{interface}]\nset_property name {interface} [get_bd_intf_ports {interface}_0]" in text
        )
    assert "connect_bd_net [get_bd_pins ps_0/fabric_clk0] [get_bd_pins ps_0/m_axi_reg_aclk] [get_bd_pins ps_rst/slowest_sync_clk]" in text
    assert "connect_bd_net [get_bd_pins ps_0/fabric_resetn0] [get_bd_pins ps_rst/ext_reset_in]" in text
    assert "connect_bd_net [get_bd_pins ps_0/fabric_clk0] [get_bd_pins ps_0/s_axi_mem_aclk]" in text
    # the job master alone on the memory side, on the bridge's clock
    assert "CONFIG.NUM_SI {1} CONFIG.NUM_MI {1} CONFIG.NUM_CLKS {1}" in text
    assert "connect_bd_intf_net [get_bd_intf_pins my_ddr_top_0/M_AXI] [get_bd_intf_pins smc/S00_AXI]" in text
    assert "connect_bd_intf_net [get_bd_intf_pins smc/M00_AXI] [get_bd_intf_pins ps_0/S_AXI_MEM]" in text
    assert "connect_bd_intf_net [get_bd_intf_pins ps_0/M_AXI_REG] [get_bd_intf_pins smc_lite/S00_AXI]" in text
    assert "connect_bd_net [get_bd_pins ps_rst/peripheral_aresetn] \\\n    [get_bd_pins smc/aresetn]" in text
    # one memory mapping, the job's; the aperture sits at the register base
    assert text.count("[get_bd_addr_segs ps_0/S_AXI_MEM/DDR_LOW] -force") == 1
    assert "-offset 0x00000000 -range 0x20000000 -target_address_space [get_bd_addr_spaces my_ddr_top_0/M_AXI]" in text
    assert "-offset 0x40001000 -range 0x00001000 -target_address_space [get_bd_addr_spaces ps_0/Data]" in text
    assert not [path for path in write_mm_ddr_job_shell_artifacts(request) if path.suffix == ".prj"]


def test_a_wide_job_reaches_the_processor_s_ddr_through_two_masters(tmp_path: Path) -> None:
    platform = _processor_platform().model_copy(update={"width_tiers": (64, 128)})
    text = mm_ddr_job_shell_project_tcl(_ddr_request(tmp_path).model_copy(update={"platform": platform, "data_width": 128}))
    assert "CONFIG.NUM_SI {2} CONFIG.NUM_MI {1} CONFIG.NUM_CLKS {1}" in text
    assert "connect_bd_intf_net [get_bd_intf_pins my_ddr_top_0/M_AXI_R] [get_bd_intf_pins smc/S00_AXI]" in text
    assert "connect_bd_intf_net [get_bd_intf_pins my_ddr_top_0/M_AXI_W] [get_bd_intf_pins smc/S01_AXI]" in text
    assert text.count("[get_bd_addr_segs ps_0/S_AXI_MEM/DDR_LOW] -force") == 2


def test_a_processor_link_and_its_ddr_come_together(tmp_path: Path) -> None:
    """A processor bridge has no memory master for the block RAM shell or a
    fabric memory controller, and the processor's DDR has no way in without
    the processor."""
    import pytest
    from pydantic import ValidationError

    fields = {"output_root": tmp_path, "hdl_sources": (), "generated_sources": (), "top_module": "top"}
    processor = _processor_platform()
    with pytest.raises(ValidationError, match="use the DDR shell"):
        MmJobShellRequest.model_validate({"platform": processor, **fields})
    with pytest.raises(ValidationError, match="come together"):
        MmDdrJobShellRequest.model_validate({"platform": processor.model_copy(update={"storage_tiers": _probe_platform().storage_tiers}), **fields})
    with pytest.raises(ValidationError, match="come together"):
        MmDdrJobShellRequest.model_validate({"platform": _probe_platform(storage_tiers=processor.storage_tiers), **fields})
