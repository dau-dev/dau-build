from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
from pydantic import ValidationError

from dau_build.platforms import (
    HostLink,
    JtagAxiMasters,
    PlaceholderPlatformError,
    PlatformDefinition,
    ProcessorPort,
    ProcessorSystem,
    ResourceBudget,
    StorageTier,
    XdmaPersonality,
    fits,
    max_lanes,
    min_lanes_for_full_rate,
    require_measured,
)
from dau_build.programmers import VivadoHwServerProgrammer
from dau_build.tests.platform_fixtures import probe_platform

# the host's executables and cable: required host facts, stated by every host option
_EXECUTABLES: dict[str, Any] = {
    "runtime_pm_executable": "dau-utils-pci-runtime-pm",
    "deadman_executable": "dau-utils-deadman",
    "jtag_cable": "digilent_hs2",
}


@dataclass(frozen=True)
class _Use:
    """Stand-in for dau-core's ResourceEnvelope (kept out of this public
    repo). fits() duck-types on these four attributes."""

    lut: int
    ff: int
    bram36: float
    dsp: int


def test_composed_platform_nested_config_is_frozen() -> None:
    platform = probe_platform()
    original_lut = platform.budget.lut
    with pytest.raises(ValidationError, match="frozen"):
        platform.budget.lut = original_lut + 1  # ty: ignore[invalid-assignment]
    assert platform.budget.lut == original_lut

    with pytest.raises(ValidationError, match="frozen"):
        platform.host_link.pcie_lanes = 8  # ty: ignore[invalid-assignment]
    with pytest.raises(ValidationError, match="frozen"):
        platform.storage_tiers[0].capacity_bytes = 2 << 30  # ty: ignore[invalid-assignment]
    with pytest.raises(ValidationError, match="frozen"):
        platform.host_link.xdma_personality.params = {}  # ty: ignore[invalid-assignment]
    with pytest.raises(TypeError):
        platform.host_link.xdma_personality.params["plltype"] = "TAMPERED"  # ty: ignore[invalid-assignment]
    with pytest.raises(TypeError):
        XdmaPersonality().params["plltype"] = "TAMPERED"  # ty: ignore[invalid-assignment]

    access = platform.host_access
    assert access is not None
    assert isinstance(access.rescan_bdfs, tuple)
    original_rescan_bdfs = access.rescan_bdfs
    with pytest.raises(TypeError):
        access.rescan_bdfs[0] = "0000:ff:00.0"  # ty: ignore[invalid-assignment]
    assert access.rescan_bdfs == original_rescan_bdfs


def test_round_trip_preserves_personality_and_constraints() -> None:
    platform = PlatformDefinition(
        name="probe",
        part="xc7k325tffg676-2",
        budget=ResourceBudget(lut=203800, ff=407600, bram36=445, dsp=840),
        host_link=HostLink(
            interface="pcie-xdma",
            pcie_lanes=8,
            xdma_personality=XdmaPersonality(params={"pl_link_cap_max_link_width": "X8", "axisten_freq": "125"}),
        ),
        storage_tiers=(
            StorageTier(
                name="ddr",
                technology="ddr",
                capacity_bytes=8 << 30,
                access="shared",
                constraints_xdc="set_property IOSTANDARD LVDS [get_ports sys_clk_clk_p]\n",
            ),
        ),
        constraints=("pins.xdc", "timing.xdc"),
        constraints_xdc="set_property CFGBVS GND [current_design]\n",
        lane_placements=((0, "GTXE2_CHANNEL_X0Y8"), (1, "GTXE2_CHANNEL_X0Y9")),
        programmer=VivadoHwServerProgrammer(),
        width_tiers=(64,),
        placeholders=("host_link.xdma_personality",),
        platform_id="TEST",
    )
    reloaded = PlatformDefinition.model_validate(platform.model_dump())
    assert reloaded == platform
    assert reloaded.host_link.xdma_personality.params["pl_link_cap_max_link_width"] == "X8"
    assert reloaded.constraints == ("pins.xdc", "timing.xdc")
    assert reloaded.lane_placements == ((0, "GTXE2_CHANNEL_X0Y8"), (1, "GTXE2_CHANNEL_X0Y9"))
    assert reloaded.placeholders == ("host_link.xdma_personality",)
    assert type(reloaded.programmer) is VivadoHwServerProgrammer


def test_personality_emits_tcl_config_and_derives_link_width() -> None:
    personality = XdmaPersonality(params={"pl_link_cap_max_link_width": "X4", "axisten_freq": "125"})
    assert personality.link_width() == 4
    assert personality.to_tcl_config() == "    CONFIG.pl_link_cap_max_link_width {X4} \\\n    CONFIG.axisten_freq {125}"


def test_validation_rejects_bad_values() -> None:
    with pytest.raises(ValidationError, match="lut must be positive"):
        ResourceBudget(lut=0, ff=1, bram36=1, dsp=1)
    with pytest.raises(ValidationError, match="lutram must be non-negative"):
        ResourceBudget(lut=1, ff=1, bram36=1, dsp=1, lutram=-1)
    with pytest.raises(ValidationError, match="dsp_multiplier_bits"):
        ResourceBudget(lut=1, ff=1, bram36=1, dsp=1, dsp_multiplier_bits=(25, 0))
    with pytest.raises(ValidationError, match="pcie_lanes"):
        HostLink(interface="pcie-xdma", pcie_lanes=3)
    with pytest.raises(ValidationError, match="expected_link_width"):
        HostLink(interface="pcie-xdma", pcie_lanes=8, expected_link_width=3)
    with pytest.raises(ValidationError, match="expected_link_speed_gts"):
        HostLink(interface="pcie-xdma", pcie_lanes=8, expected_link_speed_gts=0)
    with pytest.raises(ValidationError, match="capacity_bytes"):
        StorageTier(name="ddr", technology="ddr", capacity_bytes=0, access="shared")
    with pytest.raises(ValidationError, match="programmer"):
        PlatformDefinition.model_validate({k: v for k, v in probe_platform().model_dump().items() if k != "programmer"})
    with pytest.raises(ValidationError, match="part must be non-empty"):
        _probe_with(part="")


def test_placeholder_platform_is_refused_for_real_builds() -> None:
    placeholder = _probe_with(name="probe", placeholders=("host_link.xdma_personality", "budget"))
    with pytest.raises(PlaceholderPlatformError, match="xdma_personality"):
        require_measured(placeholder)
    # a measured board (no placeholders) passes
    require_measured(probe_platform())


def test_fits_under_and_over_budget() -> None:
    platform = probe_platform()
    report = fits(_Use(lut=2000, ff=1500, bram36=4.0, dsp=8), platform)
    assert report.fits
    assert report.headroom["lut"] == platform.budget.lut - 2000
    assert report.utilization["dsp"] == pytest.approx(8 / platform.budget.dsp)

    over = fits(_Use(lut=200000, ff=1500, bram36=4.0, dsp=8), platform)
    assert not over.fits
    assert over.headroom["lut"] < 0
    # a single over-budget resource fails the whole design
    assert over.headroom["ff"] > 0


def test_fits_exactly_at_budget_is_ok() -> None:
    platform = probe_platform()
    budget = platform.budget
    report = fits(_Use(lut=budget.lut, ff=budget.ff, bram36=budget.bram36, dsp=budget.dsp), platform)
    assert report.fits
    assert all(value == 0 for value in report.headroom.values())
    assert all(value == pytest.approx(1.0) for value in report.utilization.values())


def test_width_tiers_are_required_board_config() -> None:
    # a board's config names the tiers its memory system actually supports;
    # the model assumes none
    assert PlatformDefinition.model_fields["width_tiers"].is_required()
    assert probe_platform().width_tiers == (64, 128, 256)


def test_a_platform_lists_the_job_clocks_its_builds_may_run_at() -> None:
    """Empty by default (one clock, the platform's own); a board lists them
    fastest first. An order a build could not step down through is refused,
    and so is a declared clock that is not in the list."""
    platform = probe_platform()
    assert platform.job_clock_tiers_mhz == ()
    tiered = PlatformDefinition.model_validate({**platform.model_dump(), "job_clock_mhz": 125, "job_clock_tiers_mhz": (150, 125)})
    assert tiered.job_clock_tiers_mhz == (150, 125)
    for refused in ((125, 150), (150, 150), (150, 0)):
        with pytest.raises(ValueError, match="strictly descending"):
            PlatformDefinition.model_validate({**platform.model_dump(), "job_clock_mhz": 150, "job_clock_tiers_mhz": refused})
    for clock in (100, None):
        with pytest.raises(ValueError, match="not one of job_clock_tiers_mhz"):
            PlatformDefinition.model_validate({**platform.model_dump(), "job_clock_mhz": clock, "job_clock_tiers_mhz": (150, 125)})


def test_a_platform_lists_the_implementation_strategies_its_builds_try() -> None:
    """Empty by default (the tool's default, one build); a board whose worst
    path sits in vendor logic lists the strategies to try in its order."""
    platform = probe_platform()
    assert platform.impl_strategies == ()
    ordered = platform.model_copy(update={"impl_strategies": ("Performance_ExplorePostRoutePhysOpt", "Performance_WLBlockPlacement")})
    assert PlatformDefinition.model_validate(ordered.model_dump()).impl_strategies == (
        "Performance_ExplorePostRoutePhysOpt",
        "Performance_WLBlockPlacement",
    )


def test_width_tiers_validation() -> None:
    with pytest.raises(ValidationError, match="at least one tier"):
        _probe_with(width_tiers=())
    with pytest.raises(ValidationError, match="width_tiers"):
        _probe_with(width_tiers=(64, 96))
    with pytest.raises(ValidationError, match="duplicates"):
        _probe_with(width_tiers=(64, 64))
    assert _probe_with(width_tiers=(64, 128, 256, 512)).width_tiers == (64, 128, 256, 512)


def test_min_lanes_for_full_rate_follows_the_sizing_law() -> None:
    assert min_lanes_for_full_rate(64) == 1
    assert min_lanes_for_full_rate(128) == 2
    assert min_lanes_for_full_rate(256) == 4
    assert min_lanes_for_full_rate(512) == 8
    with pytest.raises(ValueError, match=r"\(64, 128, 256, 512\)"):
        min_lanes_for_full_rate(96)  # ty: ignore[invalid-argument-type]  # deliberately outside the tiers


def test_max_lanes_is_the_budget_ceiling() -> None:
    platform = probe_platform()
    lane = _Use(lut=1000, ff=800, bram36=0.5, dsp=1)
    # no overhead: lut allows 108, ff allows more, dsp allows 740 -> min governs
    assert max_lanes(lane, platform) == min(
        platform.budget.lut // 1000,
        platform.budget.ff // 800,
        int(platform.budget.bram36 // 0.5),
        platform.budget.dsp // 1,
    )
    # overhead shrinks the pool
    overhead = _Use(lut=platform.budget.lut - 2500, ff=0, bram36=0.0, dsp=0)
    assert max_lanes(lane, platform, overhead=overhead) == 2
    # overhead alone over budget -> 0
    too_big = _Use(lut=platform.budget.lut + 1, ff=0, bram36=0.0, dsp=0)
    assert max_lanes(lane, platform, overhead=too_big) == 0
    # a zero-cost lane is nonsense input, refused loudly
    with pytest.raises(ValueError, match="at least one resource"):
        max_lanes(_Use(lut=0, ff=0, bram36=0.0, dsp=0), platform)
    # negative components (malformed envelopes) refuse instead of
    # inflating the ceiling
    with pytest.raises(ValueError, match="nonnegative"):
        max_lanes(_Use(lut=-1, ff=0, bram36=0.0, dsp=0), platform)
    with pytest.raises(ValueError, match="nonnegative"):
        max_lanes(lane, platform, overhead=_Use(lut=-5000, ff=0, bram36=0.0, dsp=0))


def test_max_lanes_bram_arithmetic_is_exact() -> None:
    # half-BRAM units, not float floor division: N BRAM36 holds exactly
    # 2N half-BRAM lanes (415 // 0.1 == 4149.0 is the float trap)
    platform = probe_platform()
    lane = _Use(lut=1, ff=1, bram36=0.5, dsp=0)
    assert max_lanes(lane, platform) == min(platform.budget.lut, platform.budget.ff, round(platform.budget.bram36 * 2))
    # non-half-granular BRAM is not a real placement
    with pytest.raises(ValueError, match="half-BRAM granular"):
        max_lanes(_Use(lut=1, ff=1, bram36=0.3, dsp=0), platform)


def test_resolve_platform_rejects_unknown() -> None:
    from dau_build.config import resolve_platform

    with pytest.raises(KeyError, match="unknown platform"):
        resolve_platform("no-such-board")


def test_user_config_dir_overlay_adds_a_board(tmp_path) -> None:
    # a user overlay registers a brand-new board with zero dau-build source
    # changes — the board is built from scratch via hydra _target_, proving
    # the models are overlay-instantiable
    from dau_build.config import resolve_platform

    overlay = tmp_path / "user-configs"
    (overlay / "platform").mkdir(parents=True)
    (overlay / "platform" / "myboard.yaml").write_text(
        "# @package platform\n_target_: dau_build.platforms.PlatformDefinition\nname: myboard\nplatform_id: MYBD\nwidth_tiers: [64]\nprogrammer:\n  _target_: dau_build.programmers.OpenFpgaLoaderProgrammer\npart: xc7k70tfbg484-2\nbudget:\n  _target_: dau_build.platforms.ResourceBudget\n  lut: 41000\n  ff: 82000\n  bram36: 135\n  dsp: 240\nhost_link:\n  _target_: dau_build.platforms.HostLink\n  interface: pcie-xdma\n  pcie_lanes: 1\nstorage_tiers:\n  - _target_: dau_build.platforms.StorageTier\n    name: ddr\n    technology: ddr\n    capacity_bytes: 1073741824\n    access: shared"
    )
    board = resolve_platform("myboard", config_dir=str(overlay))
    assert board.name == "myboard"
    assert board.part == "xc7k70tfbg484-2"
    assert board.budget.lut == 41000
    assert board.host_link.pcie_lanes == 1
    # the packaged example board still resolves alongside the overlay
    assert resolve_platform("platforms/example/probe", config_dir=str(overlay)) == probe_platform(
        placeholders=resolve_platform("platforms/example/probe").placeholders
    )


def _probe_with(**overrides: object) -> PlatformDefinition:
    """The example board with fields replaced, RE-VALIDATED.

    Not ``model_copy(update=...)``: that skips validation on frozen models,
    and every caller here is testing a validator."""
    return PlatformDefinition.model_validate({**probe_platform().model_dump(), **overrides})


def test_effective_job_clock_distinguishes_conversion_from_frequency() -> None:
    # job_clock_mhz's PRESENCE requests a clock converter; its ABSENCE means
    # the job inherits axi_aclk, not that the frequency is unknown. The
    # example board leaves it None deliberately and still runs at 125 MHz.
    platform = probe_platform()
    assert platform.job_clock_mhz is None  # no converter
    assert platform.effective_job_clock_mhz() == 125  # but the frequency is known

    converted = platform.model_copy(update={"job_clock_mhz": 150})
    assert converted.effective_job_clock_mhz() == 150  # a converter overrides


def test_storage_tiers_declare_the_full_inventory() -> None:
    platform = probe_platform()
    names = [tier.name for tier in platform.storage_tiers]
    assert names == ["bram", "ddr"]
    bram, ddr = platform.storage_tiers
    assert bram.access == "owned" and bram.capacity_bytes == 415 * 4608
    assert ddr.access == "shared" and ddr.mig_reference_clock_hz() == 200_000_000
    # the active memory system a build instantiates is the shared tier
    assert platform.memory is ddr
    assert platform.memory.capacity_bytes == 2147483648


def _revalidated(platform, **updates):
    # model_copy(update=...) skips validation on frozen models; the validators
    # under test only run through model_validate
    return type(platform).model_validate({**platform.model_dump(), **updates})


def test_storage_tier_validators_refuse_bad_declarations() -> None:
    platform = probe_platform()
    tier = {"name": "ddr", "technology": "ddr", "capacity_bytes": 1 << 30, "access": "shared"}
    with pytest.raises(ValidationError, match="duplicate"):
        _revalidated(platform, storage_tiers=(tier, tier))
    with pytest.raises(ValidationError, match="capacity_bytes"):
        StorageTier(name="x", technology="ddr", capacity_bytes=0, access="shared")
    with pytest.raises(ValidationError, match="active_memory_tier"):
        _revalidated(platform, active_memory_tier="nonexistent")
    with pytest.raises(ValidationError, match="owned"):  # active tier must be shared
        _revalidated(platform, active_memory_tier="bram")


def test_bram_tier_capacity_coheres_with_the_budget() -> None:
    platform = probe_platform()
    bram = next(t for t in platform.storage_tiers if t.technology == "bram")
    assert bram.capacity_bytes <= platform.budget.bram36 * 4608


def test_the_example_platform_is_refused_for_hardware_work() -> None:
    """Every hardware fact on the fictional board is invented, so it must not
    build or program; config-only generation stays open. The test fixture
    clears the placeholders on purpose, so this resolves the config itself."""
    from dau_build.config import resolve_platform
    from dau_build.platforms import PlaceholderPlatformError, require_measured

    probe = resolve_platform("platforms/example/probe")
    assert probe.placeholders
    with pytest.raises(PlaceholderPlatformError, match="placeholder values"):
        require_measured(probe)


def test_host_access_checks_pci_syntax_and_privilege_tokens() -> None:
    from pydantic import ValidationError

    from dau_build.platforms import HostAccess

    ok = HostAccess(
        pci_id="10EE:7011",
        endpoint_bdf="0000:04:00.0",
        rescan_bdfs=("0000:03:01.0",),
        runtime_pm_patterns=(),
        privilege_prefix=("sudo", "-n"),
        **_EXECUTABLES,
    )
    assert ok.pci_id == "10ee:7011"
    with pytest.raises(ValidationError, match="vendor:device hex"):
        HostAccess(pci_id="xilinx", endpoint_bdf="0000:04:00.0", rescan_bdfs=(), runtime_pm_patterns=(), **_EXECUTABLES)
    with pytest.raises(ValidationError, match="dddd:bb:dd.f"):
        HostAccess(pci_id="10ee:7011", endpoint_bdf="04:00.0", rescan_bdfs=(), runtime_pm_patterns=(), **_EXECUTABLES)
    with pytest.raises(ValidationError, match="rescan_bdfs"):
        HostAccess(pci_id="10ee:7011", endpoint_bdf="0000:04:00.0", rescan_bdfs=("0000:03:01.0; rm -rf /",), runtime_pm_patterns=(), **_EXECUTABLES)
    with pytest.raises(ValidationError, match="plain argv tokens"):
        HostAccess(
            pci_id="10ee:7011",
            endpoint_bdf="0000:04:00.0",
            rescan_bdfs=(),
            runtime_pm_patterns=(),
            privilege_prefix=("sudo;", "true"),
            **_EXECUTABLES,
        )


def test_a_calibration_is_dated_and_validated() -> None:
    from dau_build.platforms import PlatformCalibration

    measured = PlatformCalibration(measured_on="2026-07-31", proven_lane_count=4, overlap_batches=12, wide_front_out_width=128)
    assert measured.proven_lane_count == 4
    assert PlatformCalibration(measured_on="2026-11-15").overlap_batches is None  # each value is optional
    bad: dict[str, Any]
    for bad in (
        {"measured_on": "last July"},
        {"measured_on": "2026-07-31", "proven_lane_count": 3},
        {"measured_on": "2026-07-31", "overlap_batches": 0},
        {"measured_on": "2026-07-31", "wide_front_out_width": 100},
    ):
        with pytest.raises(ValidationError):
            PlatformCalibration.model_validate(bad)
    board = probe_platform().model_copy(update={"calibration": measured})
    assert PlatformDefinition.model_validate(board.model_dump()).calibration == measured


def test_host_link_measurements_are_validated() -> None:
    link = HostLink(interface="pcie-xdma", pcie_lanes=4, dma_knee_bytes=15 << 20, job_tail_seconds=0.015, h2c_bytes_per_s=2_000_000_000)
    assert link.dma_knee_bytes == 15 << 20
    assert link.h2c_bytes_per_s == 2_000_000_000
    for bad in ({"dma_knee_bytes": 0}, {"job_tail_seconds": -1.0}, {"job_tail_seconds": float("inf")}, {"h2c_bytes_per_s": 0}):
        with pytest.raises(ValidationError):
            HostLink(interface="pcie-xdma", pcie_lanes=4, **bad)


def test_a_jtag_link_runs_the_job_from_the_board_clock() -> None:
    """A board with no PCIe endpoint states its oscillator, and that is the
    clock its job logic inherits. A link carries one bridge, never both."""
    link = HostLink(interface="jtag-axi", jtag_axi=JtagAxiMasters(clock_hz=100_000_000), h2c_bytes_per_s=20_000)
    platform = probe_platform(host_link=link)
    assert platform.effective_job_clock_mhz() == link.axi_clock_mhz() == 100
    assert platform.model_copy(update={"job_clock_mhz": 50}).effective_job_clock_mhz() == 50
    assert link.axi_data_bits() == 32
    assert link.pcie_lanes is None
    assert PlatformDefinition.model_validate(platform.model_dump()).host_link == link
    with pytest.raises(ValidationError, match="whole number of MHz"):
        JtagAxiMasters(clock_hz=33_333_333)
    with pytest.raises(ValidationError, match="needs pcie_lanes"):
        HostLink(interface="pcie-xdma")
    with pytest.raises(ValidationError, match="carries one bridge"):
        HostLink(interface="jtag-axi", pcie_lanes=4, jtag_axi=JtagAxiMasters(clock_hz=100_000_000))


def _processor(**overrides: Any) -> ProcessorSystem:
    fields: dict[str, Any] = {
        "vlnv": "example.com:ip:soc_ps",
        "params": {"FABRIC_CLK0_MHZ": "100"},
        "clock_hz": 100_000_000,
        "clock_pin": "fabric_clk0",
        "reset_pin": "fabric_resetn0",
        "register_master": "M_AXI_REG",
        "register_clock_pin": "m_axi_reg_aclk",
        "register_base": 0x4000_0000,
    }
    return ProcessorSystem(**{**fields, **overrides})


def test_a_processor_link_runs_the_job_from_its_fabric_clock() -> None:
    """A board whose own processor is the host states the processor's
    configuration, and its fabric clock is the clock the job inherits. The
    processor is one bridge among three, never two at once."""
    link = HostLink(interface="processor", processor=_processor())
    platform = probe_platform(host_link=link)
    assert platform.effective_job_clock_mhz() == link.axi_clock_mhz() == 100
    assert link.pcie_lanes is None
    assert PlatformDefinition.model_validate(platform.model_dump()).host_link == link
    assert link.processor is not None and link.processor.to_tcl_config() == "    CONFIG.FABRIC_CLK0_MHZ {100}"
    with pytest.raises(ValidationError, match="whole number of MHz"):
        _processor(clock_hz=33_333_333)
    with pytest.raises(ValidationError, match="needs its CONFIG parameters"):
        _processor(params={})
    with pytest.raises(ValidationError, match="carries one bridge"):
        HostLink(interface="processor", pcie_lanes=4, processor=_processor())
    with pytest.raises(ValidationError, match="carries one bridge"):
        HostLink(interface="processor", jtag_axi=JtagAxiMasters(clock_hz=100_000_000), processor=_processor())


def test_a_processor_port_is_a_tier_s_one_controller() -> None:
    port = ProcessorPort(interface="S_AXI_MEM", clock_pin="s_axi_mem_aclk", segment="S_AXI_MEM/DDR_LOW")
    tier = StorageTier(name="ps-ddr", technology="ddr", capacity_bytes=1 << 29, access="shared", processor_port=port)
    assert tier.processor_port == port
    with pytest.raises(ValidationError, match="carries a mig_prj_xml and a processor_port"):
        tier.model_validate({**tier.model_dump(), "mig_prj_xml": "<InputClkFreq>200</InputClkFreq>"})


def test_a_mig_tier_states_its_reference_clock() -> None:
    tier = StorageTier(name="ddr", technology="ddr", capacity_bytes=1 << 30, access="shared", mig_prj_xml="<InputClkFreq>166.666</InputClkFreq>")
    assert tier.mig_reference_clock_hz() == 166_666_000
    with pytest.raises(ValueError, match="InputClkFreq"):
        tier.model_copy(update={"mig_prj_xml": "<Project/>"}).mig_reference_clock_hz()


def test_the_example_platform_states_the_facts_a_sizing_model_reads() -> None:
    from dau_build.config import resolve_platform

    probe = resolve_platform("platforms/example/probe")
    assert probe.budget.lutram == 64_000
    assert probe.budget.uram == 0
    assert probe.budget.dsp_multiplier_bits == (25, 18)
    assert probe.host_link.h2c_bytes_per_s == 2_000_000_000
    assert probe.host_link.job_tail_seconds == 0.0005
