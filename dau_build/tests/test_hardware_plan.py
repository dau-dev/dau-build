import base64
import shlex
from pathlib import Path
from typing import Any

import pytest

from dau_build import hardware_plan, vivado_backend
from dau_build.build_steps import BuildStepError
from dau_build.config import model_overrides, run_request_config
from dau_build.hardware_plan import (
    HardwareToolchainConfig,
    build_and_program_plan,
    flash_plan,
    local_build_and_program_plan,
    recovery_plan,
    stage_shell_plan,
    stage_vivado_overlay_plan,
    stage_vivado_project_plan,
    thunderbolt_hold_plan,
    thunderbolt_release_plan,
    validate_bitstream_plan,
)
from dau_build.programmers import OpenFpgaLoaderProgrammer, VivadoHwServerProgrammer
from dau_build.vivado_backend import (
    VivadoBackendRequest,
    VivadoProjectGenerationRequest,
    dau_overlay_manifest,
    dau_overlay_manifest_text,
    dau_overlay_tcl,
    generate_vivado_backend_artifacts,
    generate_vivado_project_generation_artifacts,
    validate_vivado_backend_artifact_bundle,
    validate_vivado_project_artifact_bundle,
    write_dau_overlay_tcl,
)


def _run_plan(plan: str, *, plan_fields=(), **model_values):
    """Run the hardware-plan task with plan=plans/<plan> and the packaged
    bench platform for host access (dau-build carries no board defaults);
    plan_fields are plan.<k>=<v> overrides, the rest are model.<k> values."""
    return run_request_config(
        "task",
        "tasks/hardware/hardware-plan",
        # the example board declares placeholders; the plan runner tests drive fake tools, so they clear them
        overrides=[
            f"plan=plans/{plan}",
            "platform=platforms/example/probe",
            "platform.placeholders=[]",
            *plan_fields,
            *model_overrides(model_values),
        ],
    )


def _built_manifest(tmp_path: Path, *, payload: bytes = b"\x00\x01bitstream") -> tuple[Path, Path]:
    """A shell build's manifest the way the shell task writes one (built,
    digested bitstream); returns (manifest_path, the snapshot a plan programs)."""
    from dau_build.packaging import load_artifact_manifest
    from dau_build.shell_build import SHELL_BUILD_MANIFEST_NAME, flash_snapshot_path, write_shell_build_manifest

    output_root = tmp_path / "built"
    output_root.mkdir(exist_ok=True)
    (output_root / "dau_mm_job.bit").write_bytes(payload)
    (output_root / "build_mm_job.tcl").write_text("# generated\n")
    manifest_path = write_shell_build_manifest(output_root, name="test-shell", metadata={"build_status": "built", "wns_ns": 0.1})
    assert manifest_path == output_root / SHELL_BUILD_MANIFEST_NAME
    digest = next(a for a in load_artifact_manifest(manifest_path).artifacts if a.role == "bitstream").digest
    assert digest is not None
    return manifest_path, flash_snapshot_path(tmp_path / "work", digest)


EXPECTED_PCI_RESCAN_BDFS = (
    "0000:00:1c.4",
    "0000:00:1c.0",
)
EXPECTED_PCI_RESCAN_SCRIPT = (
    f"for bdf in {' '.join(EXPECTED_PCI_RESCAN_BDFS)}; "
    "do test ! -w /sys/bus/pci/devices/$bdf/rescan || "
    "echo 1 > /sys/bus/pci/devices/$bdf/rescan; "
    "done && echo 1 > /sys/bus/pci/rescan"
)
EXPECTED_LSPCI_ENDPOINT_SNIPPET = "endpoint_output=$(lspci -Dnn -d 10ee:9034 || true)"
EXPECTED_LSPCI_ENDPOINT_RETRY_SNIPPET = f"for attempt in 1 2 3; do {EXPECTED_PCI_RESCAN_SCRIPT};"


# one board's bench facts, stated explicitly: dau-build carries no board
# defaults, so tests exercising hardware steps supply their host access
# (values identical to the retired code defaults — plan texts unchanged)
DPV1_HOST_ACCESS: dict[str, Any] = {
    "expected_endpoint_id": "10ee:9034",
    "endpoint_bdf": "0000:01:00.0",
    "reset_bridge_bdf": "0000:00:1c.4",
    "jtag_cable": "digilent_hs2",
    "runtime_pm_patterns": ("Xilinx", "10ee:9034"),
    "rescan_bdfs": EXPECTED_PCI_RESCAN_BDFS,
    "runtime_pm_executable": "dau-utils-pci-runtime-pm",
    "deadman_executable": "dau-utils-deadman",
    "default_programmer": OpenFpgaLoaderProgrammer(),
}


def _bench_config(**overrides) -> "HardwareToolchainConfig":
    return HardwareToolchainConfig(**{**DPV1_HOST_ACCESS, **overrides})


# the historical overlay payload dau-build used to package as
# DEFAULT_OVERLAY_DEFINITION, kept test-local so the injection path retains
# full byte-level coverage of the proven overlay/build/manifest texts
_DPV1_SOURCE_MANAGEMENT_TCL = """set stale_dau_axil_source [get_files -quiet $dau_identity_axil_sv_legacy]
if {[llength $stale_dau_axil_source] != 0} {
    remove_files $stale_dau_axil_source
}
set locked_dau_ips [get_ips -quiet -filter {IS_LOCKED == 1}]
if {[llength $locked_dau_ips] != 0} {
    upgrade_ip $locked_dau_ips
}
foreach dau_hdl_source [list $dau_identity_registers_sv $dau_identity_axil_v] {
    if {![file exists $dau_hdl_source]} {
        error "missing DAU HDL source: $dau_hdl_source"
    }
    if {[llength [get_files -quiet $dau_hdl_source]] == 0} {
        add_files -norecurse -fileset sources_1 $dau_hdl_source
    }
    set_property library xil_defaultlib [get_files $dau_hdl_source]
    set_property used_in {synthesis implementation simulation} [get_files $dau_hdl_source]
}
set_property file_type SystemVerilog [get_files $dau_identity_registers_sv]
set_property file_type Verilog [get_files $dau_identity_axil_v]"""

_DPV1_BD_OVERLAY_TCL = """set top_bd [get_files -quiet project.srcs/sources_1/bd/Top/Top.bd]
if {[llength $top_bd] == 0} {
    error "missing Top block design at project.srcs/sources_1/bd/Top/Top.bd"
}
open_bd_design [get_files project.srcs/sources_1/bd/Top/Top.bd]
foreach net_name {axi_interconnect_0_M00_AXI Model_dout Version_dout} {
    set old_net [get_bd_intf_nets -quiet $net_name]
    if {[llength $old_net] != 0} {
        delete_bd_objs $old_net
    }
    set old_net [get_bd_nets -quiet $net_name]
    if {[llength $old_net] != 0} {
        delete_bd_objs $old_net
    }
}
foreach cell_name {dau_identity_axil_0 axi_gpio_0 Model Version} {
    set old_cell [get_bd_cells -quiet $cell_name]
    if {[llength $old_cell] != 0} {
        delete_bd_objs $old_cell
    }
}
create_bd_cell -type module -reference dau_identity_axil dau_identity_axil_0
connect_bd_intf_net -intf_net axi_interconnect_0_M00_AXI [get_bd_intf_pins axi_interconnect_0/M00_AXI] [get_bd_intf_pins dau_identity_axil_0/S_AXI]
connect_bd_net -net S00_ACLK_1 [get_bd_pins xdma_0/axi_aclk] [get_bd_pins dau_identity_axil_0/s_axi_aclk]
connect_bd_net -net S00_ARESETN_1 [get_bd_pins xdma_0/axi_aresetn] [get_bd_pins dau_identity_axil_0/s_axi_aresetn]
set dau_identity_addr_seg [lindex [get_bd_addr_segs -quiet dau_identity_axil_0/S_AXI/*] 0]
if {$dau_identity_addr_seg eq ""} {
    error "missing DAU AXI-Lite address segment for dau_identity_axil_0/S_AXI"
}
assign_bd_address -offset 0x00001000 -range 0x00001000 -target_address_space [get_bd_addr_spaces xdma_0/M_AXI_LITE] $dau_identity_addr_seg -force
set spi_ss_i_pin [get_bd_pins -quiet axi_quad_spi_0/ss_i]
if {[llength $spi_ss_i_pin] != 0} {
    if {[llength [get_bd_cells -quiet dau_spi_ss_i_tieoff]] == 0} {
        create_bd_cell -type ip -vlnv xilinx.com:ip:xlconstant:1.1 dau_spi_ss_i_tieoff
    }
    set_property -dict [list CONFIG.CONST_WIDTH {1} CONFIG.CONST_VAL {0}] [get_bd_cells dau_spi_ss_i_tieoff]
    set spi_ss_i_nets [get_bd_nets -quiet -of_objects $spi_ss_i_pin]
    if {[llength $spi_ss_i_nets] == 0} {
        connect_bd_net -net dau_spi_ss_i_tieoff_dout [get_bd_pins dau_spi_ss_i_tieoff/dout] $spi_ss_i_pin
    } elseif {[lsearch -exact $spi_ss_i_nets /dau_spi_ss_i_tieoff_dout] < 0} {
        delete_bd_objs $spi_ss_i_nets
        connect_bd_net -net dau_spi_ss_i_tieoff_dout [get_bd_pins dau_spi_ss_i_tieoff/dout] $spi_ss_i_pin
    }
}
validate_bd_design
save_bd_design
set wrapper_path [make_wrapper -files [get_files project.srcs/sources_1/bd/Top/Top.bd] -top]
if {[llength [get_files -quiet $wrapper_path]] == 0} {
    add_files -norecurse -fileset sources_1 $wrapper_path
}
set_property -name "top" -value "Top_wrapper" -objects [get_filesets sources_1]
update_compile_order -fileset sources_1
set dau_identity_ooc_runs [get_runs -quiet *dau_identity_axil*]
if {[llength $dau_identity_ooc_runs] != 0} {
    reset_run $dau_identity_ooc_runs
}"""


def _dpv1_overlay_definition():
    return vivado_backend.VivadoOverlayDefinition(
        hdl_source_vars=(
            ("dau_identity_registers_sv", "dau_identity_registers.sv"),
            ("dau_identity_axil_v", "dau_identity_axil.v"),
            ("dau_identity_axil_sv_legacy", "dau_identity_axil.sv"),
        ),
        source_management_tcl=_DPV1_SOURCE_MANAGEMENT_TCL,
        bd_overlay_tcl=_DPV1_BD_OVERLAY_TCL,
        runtime_manifest_entries=(
            ("dau_identity_registers_sv", "$dau_identity_registers_sv"),
            ("dau_identity_axil_v", "$dau_identity_axil_v"),
            ("dau_identity_axil_cell", "dau_identity_axil_0"),
            ("dau_identity_ooc_runs", "$dau_identity_ooc_runs"),
            ("spi_ss_i_tieoff", "dau_spi_ss_i_tieoff"),
        ),
        static_manifest_items=(
            ("dau_identity_axil_cell", "dau_identity_axil_0"),
            ("spi_ss_i_tieoff", "dau_spi_ss_i_tieoff"),
        ),
        lane_placements=(
            (
                "Top_i/xdma_0/inst/Top_xdma_0_0_pcie2_to_pcie3_wrapper_i/pcie2_ip_i/inst/inst/gt_top_i/pipe_wrapper_i/pipe_lane[3].gt_wrapper_i/gtp_channel.gtpe2_channel_i",
                "GTPE2_CHANNEL_X0Y7",
            ),
            (
                "Top_i/xdma_0/inst/Top_xdma_0_0_pcie2_to_pcie3_wrapper_i/pcie2_ip_i/inst/inst/gt_top_i/pipe_wrapper_i/pipe_lane[0].gt_wrapper_i/gtp_channel.gtpe2_channel_i",
                "GTPE2_CHANNEL_X0Y6",
            ),
            (
                "Top_i/xdma_0/inst/Top_xdma_0_0_pcie2_to_pcie3_wrapper_i/pcie2_ip_i/inst/inst/gt_top_i/pipe_wrapper_i/pipe_lane[2].gt_wrapper_i/gtp_channel.gtpe2_channel_i",
                "GTPE2_CHANNEL_X0Y5",
            ),
            (
                "Top_i/xdma_0/inst/Top_xdma_0_0_pcie2_to_pcie3_wrapper_i/pcie2_ip_i/inst/inst/gt_top_i/pipe_wrapper_i/pipe_lane[1].gt_wrapper_i/gtp_channel.gtpe2_channel_i",
                "GTPE2_CHANNEL_X0Y4",
            ),
        ),
    )


def test_hardware_plan_source_fixtures_do_not_embed_local_hardware_paths() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    checked_files = (Path(__file__), repo_root / "README.md")
    forbidden_fragments = tuple(
        "".join(parts)
        for parts in (
            ("/", "Users", "/"),
            ("/home/", "tim", "kpaine"),
            ("10.", "0.", "1."),
            ("48:", "21:"),
            ("root@", "n", "uc"),
            ("n", "uc", "1"),
            ("n", "uc", "2"),
            ("tim", "kpaine"),
        )
    )

    leaks = [
        f"{path.relative_to(repo_root)} contains {fragment}"
        for path in checked_files
        for fragment in forbidden_fragments
        if fragment in path.read_text()
    ]

    assert leaks == []


def test_hardware_plan_module_emits_no_private_package_imports() -> None:
    # dau-build is public: the smoke payload is injected via `smoke_command`,
    # never hardcoded here as dau_core/dau_driver imports
    source = Path(hardware_plan.__file__).read_text()
    for fragment in ("from dau_core", "import dau_core", "from dau_driver", "import dau_driver"):
        assert fragment not in source


def _decode_write_text_step_source(step) -> str:
    tokens = shlex.split(step.argv[2])
    payload = tokens[tokens.index("%s") + 1]
    return base64.b64decode(payload).decode("utf-8")


def _write_backend_artifacts(request: VivadoBackendRequest):
    artifacts = generate_vivado_backend_artifacts(request)
    artifacts.overlay_tcl_path.parent.mkdir(parents=True, exist_ok=True)
    artifacts.overlay_tcl_path.write_text(artifacts.overlay_tcl_text, encoding="utf-8")
    artifacts.build_tcl_path.parent.mkdir(parents=True, exist_ok=True)
    artifacts.build_tcl_path.write_text(artifacts.build_tcl_text, encoding="utf-8")
    artifacts.manifest_path.parent.mkdir(parents=True, exist_ok=True)
    artifacts.manifest_path.write_text(artifacts.manifest_text, encoding="utf-8")
    artifacts.command_plan_path.parent.mkdir(parents=True, exist_ok=True)
    artifacts.command_plan_path.write_text(artifacts.command_plan_text, encoding="utf-8")
    return artifacts


def _write_project_artifacts(request: VivadoProjectGenerationRequest):
    artifacts = generate_vivado_project_generation_artifacts(request)
    backend_artifacts = artifacts.backend_artifacts
    artifacts.project_manifest_path.parent.mkdir(parents=True, exist_ok=True)
    artifacts.project_manifest_path.write_text(artifacts.project_manifest_text, encoding="utf-8")
    backend_artifacts.overlay_tcl_path.parent.mkdir(parents=True, exist_ok=True)
    backend_artifacts.overlay_tcl_path.write_text(backend_artifacts.overlay_tcl_text, encoding="utf-8")
    backend_artifacts.build_tcl_path.parent.mkdir(parents=True, exist_ok=True)
    backend_artifacts.build_tcl_path.write_text(backend_artifacts.build_tcl_text, encoding="utf-8")
    backend_artifacts.manifest_path.parent.mkdir(parents=True, exist_ok=True)
    backend_artifacts.manifest_path.write_text(backend_artifacts.manifest_text, encoding="utf-8")
    backend_artifacts.command_plan_path.parent.mkdir(parents=True, exist_ok=True)
    backend_artifacts.command_plan_path.write_text(backend_artifacts.command_plan_text, encoding="utf-8")
    return artifacts


def test_structured_vivado_backend_request_records_ci_artifact_contract() -> None:
    request = VivadoBackendRequest(
        dau_core_hdl_root=Path("/repo/dau-core/dau_core/hdl"),
        build_root=Path("/repo/dau-build/outputs/vivado"),
        artifact_stem="dau-ci",
        platform="vivado-xdma",
        shell="seeded-xdma",
        operator_set=("identity", "sum_i64"),
        register_map_version="0.1",
        stream_protocol_version="0.2",
        overlay_tcl=Path("scripts/dau_ci_overlay.tcl"),
        bitstream_path=Path("artifacts/dau-ci.bit"),
        vivado_settings=Path("/tools/Vivado/settings64.sh"),
        vivado_executable="vivado2025.1",
    )

    artifacts = generate_vivado_backend_artifacts(request)

    manifest = dict(line.split("=", 1) for line in artifacts.manifest_text.splitlines())
    assert artifacts.overlay_tcl_path == Path("/repo/dau-build/outputs/vivado/scripts/dau_ci_overlay.tcl")
    assert artifacts.manifest_path == Path("/repo/dau-build/outputs/vivado/dau-ci.manifest")
    assert artifacts.command_plan_path == Path("/repo/dau-build/outputs/vivado/dau-ci.plan")
    assert artifacts.bitstream_path == Path("/repo/dau-build/outputs/vivado/artifacts/dau-ci.bit")
    assert manifest["backend"] == "dau_build.vivado_backend.vivado_overlay"
    assert manifest["platform"] == "vivado-xdma"
    assert manifest["shell"] == "seeded-xdma"
    assert manifest["artifact_stem"] == "dau-ci"
    assert manifest["build_root"] == "/repo/dau-build/outputs/vivado"
    assert manifest["overlay"] == "scripts/dau_ci_overlay.tcl"
    assert manifest["bitstream"] == "artifacts/dau-ci.bit"
    assert manifest["manifest"] == "dau-ci.manifest"
    assert manifest["command_plan"] == "dau-ci.plan"
    assert manifest["register_map_version"] == "0.1"
    assert manifest["stream_protocol_version"] == "0.2"
    assert manifest["operator_set"] == "identity,sum_i64"
    assert manifest["vivado_settings"] == "/tools/Vivado/settings64.sh"
    assert manifest["vivado_executable"] == "vivado2025.1"
    assert "cd /repo/dau-build/outputs/vivado" in artifacts.command_plan_text
    assert 'puts $manifest_file "overlay=scripts/dau_ci_overlay.tcl"' in artifacts.overlay_tcl_text
    assert 'puts $manifest_file "bitstream=artifacts/dau-ci.bit"' in artifacts.overlay_tcl_text
    assert "vivado2025.1 -mode batch -source scripts/dau_ci_overlay.tcl" in artifacts.command_plan_text


def test_structured_vivado_backend_request_supports_source_only_vivado_wrapper() -> None:
    request = VivadoBackendRequest(
        platform="vivado-xdma",
        shell="xdma-shell",
        register_map_version="0.3",
        dau_core_hdl_root=Path("/repo/dau-core/dau_core/hdl"),
        build_root=Path("/repo/dau-build/outputs/vivado"),
        artifact_stem="dau-ci",
        overlay_tcl=Path("scripts/dau_ci_overlay.tcl"),
        vivado_settings=Path("/tools/Vivado/settings64.sh"),
        vivado_executable="vivado",
        vivado_invocation="source-only",
    )

    artifacts = generate_vivado_backend_artifacts(request)

    manifest = dict(line.split("=", 1) for line in artifacts.manifest_text.splitlines())
    assert manifest["vivado_invocation"] == "source-only"
    assert "cd /repo/dau-build/outputs/vivado" in artifacts.command_plan_text
    assert ". /tools/Vivado/settings64.sh" not in artifacts.command_plan_text
    assert "vivado -mode batch -source" not in artifacts.command_plan_text
    assert "vivado scripts/dau_ci_overlay.tcl" in artifacts.command_plan_text
    assert "vivado scripts/dau_build.tcl" in artifacts.command_plan_text


def test_structured_vivado_backend_request_supports_source_only_mount_root(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    build_root = repo_root / "dau-build" / "outputs" / "vivado-xdma"
    bundle_root = repo_root / "dau-build" / "outputs" / "dau-bundle"
    (bundle_root / "generated").mkdir(parents=True)
    (bundle_root / "rtl").mkdir()
    (bundle_root / "generated" / "dau_identity_top.sv").write_text("module dau_identity_top; endmodule\n", encoding="utf-8")
    (bundle_root / "rtl" / "operator.sv").write_text("module operator; endmodule\n", encoding="utf-8")
    bundle_path = bundle_root / "dau-identity.artifacts.yaml"
    bundle_path.write_text(
        "schema: artlink.manifest/v0\nname: dau-identity\nartifacts:\n  - path: generated/dau_identity_top.sv\n    kind: source\n    role: generated-top\n    language: systemverilog\n    provides:\n      - kind: hdl-module\n        name: dau_identity_top\n  - path: rtl/operator.sv\n    kind: source\n    role: hdl-source\n    language: systemverilog\n    provides:\n      - kind: hdl-module\n        name: operator\n",
        encoding="utf-8",
    )
    request = VivadoBackendRequest(
        platform="vivado-xdma",
        shell="xdma-shell",
        register_map_version="0.3",
        dau_core_hdl_root=repo_root / "dau-core" / "dau_core" / "hdl",
        build_root=build_root,
        artifact_stem="dau-ci",
        dau_artifact_bundle_path=bundle_path,
        vivado_invocation="source-only",
        vivado_mount_root=repo_root,
        overlay_definition=_dpv1_overlay_definition(),
    )

    artifacts = generate_vivado_backend_artifacts(request)
    manifest = dict(line.split("=", 1) for line in artifacts.manifest_text.splitlines())

    assert artifacts.overlay_driver_tcl_path == build_root / "scripts" / "dau_overlay.driver.tcl"
    assert artifacts.build_driver_tcl_path == build_root / "scripts" / "dau_build.driver.tcl"
    assert artifacts.overlay_driver_tcl_text == "cd dau-build/outputs/vivado-xdma\nsource scripts/dau_overlay.tcl\n"
    assert artifacts.build_driver_tcl_text == "cd dau-build/outputs/vivado-xdma\nsource scripts/dau_build.tcl\n"
    assert manifest["vivado_mount_root"] == repo_root.as_posix()
    assert manifest["dau_artifact_bundle"] == "../dau-bundle/dau-identity.artifacts.yaml"
    assert manifest["dau_generated_top"] == "../dau-bundle/generated/dau_identity_top.sv"
    assert manifest["dau_bundle_hdl_sources"] == "../dau-bundle/generated/dau_identity_top.sv,../dau-bundle/rtl/operator.sv"
    assert repo_root.as_posix() not in artifacts.overlay_tcl_text
    assert 'set dau_identity_registers_sv [file normalize "../../../dau-core/dau_core/hdl/dau_identity_registers.sv"]' in artifacts.overlay_tcl_text
    assert '[file normalize "../dau-bundle/generated/dau_identity_top.sv"]' in artifacts.overlay_tcl_text
    assert f"cd {repo_root.as_posix()}" in artifacts.command_plan_text
    assert "vivado dau-build/outputs/vivado-xdma/scripts/dau_overlay.driver.tcl" in artifacts.command_plan_text
    assert "rm -f dau-build/outputs/vivado-xdma/Top.v" in artifacts.command_plan_text
    assert "vivado dau-build/outputs/vivado-xdma/scripts/dau_build.driver.tcl" in artifacts.command_plan_text

    artifacts.overlay_tcl_path.parent.mkdir(parents=True, exist_ok=True)
    artifacts.overlay_tcl_path.write_text(artifacts.overlay_tcl_text, encoding="utf-8")
    artifacts.manifest_path.write_text(artifacts.manifest_text, encoding="utf-8")
    artifacts.command_plan_path.write_text(artifacts.command_plan_text, encoding="utf-8")
    validation = validate_vivado_backend_artifact_bundle(build_root, manifest_path=Path("dau-ci.manifest"), command_plan_path=Path("dau-ci.plan"))

    assert validation.ok


def test_structured_vivado_backend_request_consumes_dau_artifact_bundle(tmp_path: Path) -> None:
    bundle_root = tmp_path / "dau-bundle"
    (bundle_root / "generated").mkdir(parents=True)
    (bundle_root / "rtl").mkdir()
    (bundle_root / "generated" / "dau_identity_top.sv").write_text("module dau_identity_top; endmodule\n", encoding="utf-8")
    (bundle_root / "rtl" / "operator.sv").write_text("module operator; endmodule\n", encoding="utf-8")
    bundle_path = bundle_root / "dau-identity.artifacts.yaml"
    bundle_path.write_text(
        "schema: artlink.manifest/v0\nname: dau-identity\nartifacts:\n  - path: generated/dau_identity_top.sv\n    kind: source\n    role: generated-top\n    language: systemverilog\n    provides:\n      - kind: hdl-module\n        name: dau_identity_top\n  - path: rtl/operator.sv\n    kind: source\n    role: hdl-source\n    language: systemverilog\n    provides:\n      - kind: hdl-module\n        name: operator\n",
        encoding="utf-8",
    )
    request = VivadoBackendRequest(
        platform="vivado-xdma",
        shell="xdma-shell",
        register_map_version="0.3",
        dau_core_hdl_root=Path("/repo/dau-core/dau_core/hdl"),
        build_root=tmp_path / "vivado-xdma",
        artifact_stem="dau-ci",
        dau_artifact_bundle_path=bundle_path,
    )

    artifacts = generate_vivado_backend_artifacts(request)

    manifest = dict(line.split("=", 1) for line in artifacts.manifest_text.splitlines())
    generated_top = (bundle_root / "generated" / "dau_identity_top.sv").resolve().as_posix()
    operator_source = (bundle_root / "rtl" / "operator.sv").resolve().as_posix()
    assert manifest["dau_artifact_bundle"] == bundle_path.resolve().as_posix()
    assert manifest["dau_generated_top"] == generated_top
    assert manifest["dau_bundle_hdl_sources"] == f"{generated_top},{operator_source}"
    assert "set dau_bundle_hdl_sources [list" in artifacts.overlay_tcl_text
    assert generated_top in artifacts.overlay_tcl_text
    assert operator_source in artifacts.overlay_tcl_text
    assert "foreach dau_bundle_hdl_source" in artifacts.overlay_tcl_text
    assert f'puts $manifest_file "dau_artifact_bundle={bundle_path.resolve().as_posix()}"' in artifacts.overlay_tcl_text
    assert f'puts $manifest_file "dau_generated_top={generated_top}"' in artifacts.overlay_tcl_text


def test_structured_vivado_project_generation_request_records_workdir_inputs() -> None:
    request = VivadoProjectGenerationRequest(
        source_shell_root=Path("/repo/projects/vivado-shell"),
        work_root=Path("/repo/dau-build/outputs/vivado"),
        dau_core_root=Path("/repo/dau-core"),
        dau_driver_root=Path("/repo/dau-driver"),
        dau_utils_root=Path("/repo/dau-utils"),
        dau_build_manifest_path=Path("/repo/dau-build/outputs/dau-identity/dau-identity.manifest"),
        dau_top_sv_path=Path("/repo/dau-build/outputs/dau-identity/generated/dau_identity_top.sv"),
        artifact_stem="dau-ci",
        platform="vivado-xdma",
        shell="seeded-xdma",
        operator_set=("identity", "sum_i64"),
        register_map_version="0.1",
        stream_protocol_version="0.2",
        overlay_tcl=Path("scripts/dau_ci_overlay.tcl"),
        bitstream_path=Path("artifacts/dau-ci.bit"),
        vivado_settings=Path("/tools/Vivado/settings64.sh"),
        vivado_executable="vivado2025.1",
    )

    artifacts = generate_vivado_project_generation_artifacts(request)

    manifest = dict(line.split("=", 1) for line in artifacts.project_manifest_text.splitlines())
    assert artifacts.project_manifest_path == Path("/repo/dau-build/outputs/vivado/dau-ci.project")
    assert artifacts.backend_artifacts.manifest_path == Path("/repo/dau-build/outputs/vivado/dau-ci.manifest")
    assert manifest["project_generator"] == "dau_build.vivado_backend.vivado_project"
    assert manifest["source_shell_root"] == "/repo/projects/vivado-shell"
    assert manifest["work_root"] == "/repo/dau-build/outputs/vivado"
    assert manifest["dau_core_root"] == "/repo/dau-core"
    assert manifest["dau_core_hdl_root"] == "/repo/dau-core/dau_core/hdl"
    assert manifest["dau_driver_root"] == "/repo/dau-driver"
    assert manifest["dau_utils_root"] == "/repo/dau-utils"
    assert manifest["dau_build_manifest"] == "/repo/dau-build/outputs/dau-identity/dau-identity.manifest"
    assert manifest["dau_top_sv"] == "/repo/dau-build/outputs/dau-identity/generated/dau_identity_top.sv"
    assert manifest["backend_manifest"] == "dau-ci.manifest"
    assert manifest["backend_command_plan"] == "dau-ci.plan"
    assert manifest["overlay_tcl"] == "scripts/dau_ci_overlay.tcl"
    assert manifest["build_tcl"] == "scripts/dau_build.tcl"
    assert manifest["bitstream"] == "artifacts/dau-ci.bit"
    assert manifest["xdma_module"] == "sw/xdma/xdma.ko"
    assert manifest["vivado_invocation"] == "standard"
    stage = shlex.split(manifest["stage_command"])
    assert stage[:2] == ["dau-build", "task=tasks/stage/stage-vivado-overlay"]
    assert "model.source_shell_root='/repo/projects/vivado-shell'" in stage
    assert "model.operator_set=['identity','sum_i64']" in stage
    build = shlex.split(manifest["build_command"])
    assert build[:2] == ["dau-build", "task=tasks/build/build-vivado-artifacts"]
    assert {"model.manifest_path='dau-ci.manifest'", "model.command_plan_path='dau-ci.plan'", "model.project_manifest_path='dau-ci.project'"} <= set(
        build
    )
    validate = shlex.split(manifest["validate_command"])
    assert validate[:2] == ["dau-build", "task=tasks/validate/validate-vivado-artifacts"]
    assert {"model.manifest_path='dau-ci.manifest'", "model.command_plan_path='dau-ci.plan'", "model.project_manifest_path='dau-ci.project'"} <= set(
        validate
    )


@pytest.mark.parametrize(
    "variant",
    [
        {},
        {"vivado_settings": Path("/tools/Vivado/settings64.sh"), "dau_artifact_bundle_path": Path("/repo/out/dau-ci.artifacts.yaml")},
        {"vivado_invocation": "source-only", "vivado_mount_root": Path("/repo")},
        {"overlay_definition": vivado_backend.VivadoOverlayDefinition(), "operator_set": ("identity", "sum_i64")},
    ],
)
def test_every_recorded_project_command_composes_under_the_cli(variant: dict[str, Any]) -> None:
    """The project manifest's stage/build/validate commands are replayed with
    the dau-build CLI, so each must compose (path-style task key, model.*
    field overrides) to a model whose fields are the recorded values."""
    from hydra.utils import instantiate
    from omegaconf import OmegaConf

    from dau_build.config import compose_config

    request = VivadoProjectGenerationRequest(
        source_shell_root=Path("/repo/projects/vivado-shell"),
        work_root=Path("/repo/out/vivado"),
        dau_core_root=Path("/repo/dau-core"),
        dau_driver_root=Path("/repo/dau-driver"),
        artifact_stem="dau-ci",
        register_map_version="0.3",
        platform="vivado-xdma",
        shell="xdma-shell",
        **variant,
    )
    project = vivado_backend.vivado_project_generation_manifest(request)
    manifest = dict(project.items())
    for key in ("stage_command", "build_command", "validate_command"):
        argv = shlex.split(manifest[key])
        assert argv[0] == "dau-build"
        cfg = compose_config(argv[1:]).cfg
        assert cfg.model.work_root == "/repo/out/vivado"
        if OmegaConf.is_missing(cfg.model, "overlay_definition"):
            # the injected-definition marker: replay must supply the definition
            assert "overlay_definition" in variant
            continue
        model = instantiate(cfg.model, _convert_="all")
        assert model.work_root == request.work_root
    assert (
        vivado_backend._validate_project_manifest_commands(
            project_manifest=project,
            manifest_path=request.backend_request.resolved_manifest_path,
            command_plan_path=request.backend_request.resolved_command_plan_path,
        )
        == ()
    )


def test_project_command_validation_refuses_a_command_that_does_not_compose() -> None:
    request = VivadoProjectGenerationRequest(
        platform="vivado-xdma",
        shell="xdma-shell",
        source_shell_root=Path("/repo/projects/vivado-shell"),
        work_root=Path("/repo/out/vivado"),
        dau_core_root=Path("/repo/dau-core"),
        dau_driver_root=Path("/repo/dau-driver"),
        register_map_version="0.3",
    )
    paths = {"manifest_path": request.backend_request.resolved_manifest_path, "command_plan_path": request.backend_request.resolved_command_plan_path}
    # the shape these commands used to be recorded in: a bare task name and flat field overrides
    manifest = vivado_backend.vivado_project_generation_manifest(request).model_copy(
        update={
            "build_command": "dau-build task=tasks/build/build-vivado-artifacts work_root=/repo/out/vivado",
            "validate_command": "dau-build task=validate-vivado-artifacts model.work_root=/repo/out/vivado",
        }
    )
    errors = vivado_backend._validate_project_manifest_commands(project_manifest=manifest, **paths)
    assert any(error.startswith("project build_command does not compose") for error in errors)
    assert any(error.startswith("project validate_command task mismatch") for error in errors)


def test_structured_vivado_project_generation_records_source_only_vivado_wrapper() -> None:
    request = VivadoProjectGenerationRequest(
        platform="vivado-xdma",
        shell="xdma-shell",
        register_map_version="0.3",
        source_shell_root=Path("/repo/projects/vivado-shell"),
        work_root=Path("/repo/dau-build/outputs/vivado"),
        dau_core_root=Path("/repo/dau-core"),
        dau_driver_root=Path("/repo/dau-driver"),
        artifact_stem="dau-ci",
        vivado_invocation="source-only",
    )

    artifacts = generate_vivado_project_generation_artifacts(request)

    manifest = dict(line.split("=", 1) for line in artifacts.project_manifest_text.splitlines())
    assert manifest["vivado_invocation"] == "source-only"
    assert "model.vivado_invocation='source-only'" in shlex.split(manifest["stage_command"])
    assert "model.vivado_invocation='source-only'" in shlex.split(manifest["build_command"])


def test_validate_structured_backend_artifact_bundle_accepts_generated_bundle(tmp_path: Path) -> None:
    artifacts = _write_backend_artifacts(
        VivadoBackendRequest(
            register_map_version="0.3",
            dau_core_hdl_root=Path("/repo/dau-core/dau_core/hdl"),
            build_root=tmp_path,
            artifact_stem="dau-ci",
            platform="vivado-xdma",
            shell="seeded-xdma",
            operator_set=("identity", "sum_i64"),
            overlay_tcl=Path("scripts/dau_ci_overlay.tcl"),
            bitstream_path=Path("artifacts/dau-ci.bit"),
            vivado_settings=Path("/tools/Vivado/settings64.sh"),
            vivado_executable="vivado2025.1",
        )
    )

    validation = validate_vivado_backend_artifact_bundle(
        tmp_path,
        manifest_path=Path("dau-ci.manifest"),
        command_plan_path=Path("dau-ci.plan"),
    )

    assert validation.manifest is not None
    manifest = dict(validation.manifest.items())
    assert validation.ok
    assert validation.errors == ()
    assert validation.overlay_tcl_path == artifacts.overlay_tcl_path
    assert validation.command_plan_path == artifacts.command_plan_path
    assert validation.bitstream_path == artifacts.bitstream_path
    assert manifest["platform"] == "vivado-xdma"
    assert manifest["shell"] == "seeded-xdma"
    assert manifest["operator_set"] == "identity,sum_i64"


def test_validate_structured_backend_artifact_bundle_accepts_built_outputs(tmp_path: Path) -> None:
    artifacts = _write_backend_artifacts(
        VivadoBackendRequest(
            platform="vivado-xdma",
            shell="xdma-shell",
            register_map_version="0.3",
            dau_core_hdl_root=Path("/repo/dau-core/dau_core/hdl"),
            build_root=tmp_path,
            artifact_stem="dau-ci",
            overlay_tcl=Path("scripts/dau_ci_overlay.tcl"),
            bitstream_path=Path("artifacts/dau-ci.bit"),
        )
    )
    for path in (artifacts.bitstream_path, artifacts.resource_summary_path, artifacts.timing_summary_path, artifacts.vivado_log_path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("built\n", encoding="utf-8")
    artifacts.manifest_path.write_text(
        artifacts.manifest_text.replace("build_status=planned", "wns_ns=0.125\nbuild_status=built"),
        encoding="utf-8",
    )

    validation = validate_vivado_backend_artifact_bundle(
        tmp_path,
        manifest_path=Path("dau-ci.manifest"),
        command_plan_path=Path("dau-ci.plan"),
    )

    assert validation.ok
    assert validation.build_status == "built"
    assert validation.resource_summary_path == artifacts.resource_summary_path
    assert validation.timing_summary_path == artifacts.timing_summary_path
    assert validation.vivado_log_path == artifacts.vivado_log_path


def test_validate_structured_backend_artifact_bundle_rejects_built_status_without_reports(tmp_path: Path) -> None:
    artifacts = _write_backend_artifacts(
        VivadoBackendRequest(
            platform="vivado-xdma",
            shell="xdma-shell",
            register_map_version="0.3",
            dau_core_hdl_root=Path("/repo/dau-core/dau_core/hdl"),
            build_root=tmp_path,
            artifact_stem="dau-ci",
            overlay_tcl=Path("scripts/dau_ci_overlay.tcl"),
            bitstream_path=Path("artifacts/dau-ci.bit"),
        )
    )
    artifacts.manifest_path.write_text(
        artifacts.manifest_text.replace("build_status=planned", "wns_ns=0.25\nbuild_status=built"),
        encoding="utf-8",
    )

    validation = validate_vivado_backend_artifact_bundle(
        tmp_path,
        manifest_path=Path("dau-ci.manifest"),
        command_plan_path=Path("dau-ci.plan"),
    )

    assert not validation.ok
    assert f"build_status=built but missing bitstream: {artifacts.bitstream_path}" in validation.errors
    assert f"build_status=built but missing resource_summary: {artifacts.resource_summary_path}" in validation.errors
    assert f"build_status=built but missing timing_summary: {artifacts.timing_summary_path}" in validation.errors
    assert f"build_status=built but missing vivado_log: {artifacts.vivado_log_path}" in validation.errors


def test_validate_structured_project_artifact_bundle_accepts_generated_bundle(tmp_path: Path) -> None:
    artifacts = _write_project_artifacts(
        VivadoProjectGenerationRequest(
            register_map_version="0.3",
            source_shell_root=Path("/repo/projects/vivado-shell"),
            work_root=tmp_path,
            dau_core_root=Path("/repo/dau-core"),
            dau_driver_root=Path("/repo/dau-driver"),
            dau_utils_root=Path("/repo/dau-utils"),
            artifact_stem="dau-ci",
            platform="vivado-xdma",
            shell="seeded-xdma",
            operator_set=("identity", "sum_i64"),
            overlay_tcl=Path("scripts/dau_ci_overlay.tcl"),
            bitstream_path=Path("artifacts/dau-ci.bit"),
            vivado_settings=Path("/tools/Vivado/settings64.sh"),
            vivado_executable="vivado2025.1",
        )
    )

    validation = validate_vivado_project_artifact_bundle(
        tmp_path,
        project_manifest_path=Path("dau-ci.project"),
        manifest_path=Path("dau-ci.manifest"),
        command_plan_path=Path("dau-ci.plan"),
    )

    assert validation.ok
    assert validation.errors == ()
    assert validation.project_manifest_path == artifacts.project_manifest_path
    assert validation.backend_validation.ok
    assert validation.project_manifest is not None
    assert validation.project_manifest.backend_manifest == "dau-ci.manifest"


def test_validate_structured_project_artifact_bundle_reports_backend_manifest_mismatch(tmp_path: Path) -> None:
    artifacts = _write_project_artifacts(
        VivadoProjectGenerationRequest(
            platform="vivado-xdma",
            shell="xdma-shell",
            register_map_version="0.3",
            source_shell_root=Path("/repo/projects/vivado-shell"),
            work_root=tmp_path,
            dau_core_root=Path("/repo/dau-core"),
            dau_driver_root=Path("/repo/dau-driver"),
            artifact_stem="dau-ci",
        )
    )
    artifacts.project_manifest_path.write_text(
        artifacts.project_manifest_text.replace("backend_manifest=dau-ci.manifest", "backend_manifest=wrong.manifest"), encoding="utf-8"
    )

    validation = validate_vivado_project_artifact_bundle(
        tmp_path,
        project_manifest_path=Path("dau-ci.project"),
        manifest_path=Path("dau-ci.manifest"),
        command_plan_path=Path("dau-ci.plan"),
    )

    assert not validation.ok
    assert "project backend manifest mismatch: wrong.manifest != dau-ci.manifest" in validation.errors


def test_validate_structured_backend_artifact_bundle_reports_missing_overlay(tmp_path: Path) -> None:
    artifacts = _write_backend_artifacts(
        VivadoBackendRequest(
            platform="vivado-xdma",
            shell="xdma-shell",
            register_map_version="0.3",
            dau_core_hdl_root=Path("/repo/dau-core/dau_core/hdl"),
            build_root=tmp_path,
            artifact_stem="dau-ci",
            overlay_tcl=Path("scripts/dau_ci_overlay.tcl"),
        )
    )
    artifacts.overlay_tcl_path.unlink()

    validation = validate_vivado_backend_artifact_bundle(
        tmp_path,
        manifest_path=Path("dau-ci.manifest"),
        command_plan_path=Path("dau-ci.plan"),
    )

    assert not validation.ok
    assert validation.errors == (f"missing overlay Tcl: {artifacts.overlay_tcl_path}",)


def test_backend_build_tcl_guards_legacy_xdma_lane_cells() -> None:
    build_tcl = vivado_backend.vivado_build_tcl(lane_placements=_dpv1_overlay_definition().lane_placements)

    assert "get_cells -quiet $cell_path" in build_tcl
    assert "skipping missing PCIe lane cell" in build_tcl
    assert "reset_property LOC [get_cells" not in build_tcl


def test_hardware_toolchain_defaults_point_at_existing_vivado_project_layout() -> None:
    config = HardwareToolchainConfig(work_root=Path("/repo/projects/vivado-shell"))

    assert config.project_tcl == Path("/repo/projects/vivado-shell/project.tcl")
    assert config.bitstream == Path("/repo/projects/vivado-shell/project.runs/impl_1/Top_wrapper.bit")


def test_stage_shell_plan_copies_seed_to_generated_workdir() -> None:
    config = HardwareToolchainConfig(work_root=Path("/repo/dau-build/outputs/vivado"))

    steps = stage_shell_plan(
        config,
        source_shell_root=Path("/repo/reference/vivado-shell"),
    )

    assert [step.name for step in steps] == ["stage-shell"]
    assert steps[0].argv[0:2] == ("sh", "-c")
    assert "mkdir -p /repo/dau-build/outputs" in steps[0].argv[2]
    assert "rsync -a --delete --delete-excluded" in steps[0].argv[2]
    assert "--exclude .Xil" in steps[0].argv[2]
    assert "--exclude project.gen" in steps[0].argv[2]
    assert "--exclude project.runs" in steps[0].argv[2]
    assert "/repo/reference/vivado-shell/ /repo/dau-build/outputs/vivado/" in steps[0].argv[2]


def test_recovery_plan_keeps_reprogramming_and_pcie_rescan_as_separate_steps() -> None:
    config = _bench_config(work_root=Path("/repo/projects/vivado-shell"))

    steps = recovery_plan(config)

    assert [step.name for step in steps] == ["thunderbolt-hold", "remove-endpoint", "program-volatile", "pci-rescan", "lspci-endpoint"]
    assert steps[1].argv == (
        "sh",
        "-c",
        "test ! -e /sys/bus/pci/devices/0000:01:00.0/remove || echo 1 > /sys/bus/pci/devices/0000:01:00.0/remove",
    )
    assert steps[2].argv == ("openFPGALoader", "-c", "digilent_hs2", "/repo/projects/vivado-shell/project.runs/impl_1/Top_wrapper.bit")
    assert steps[3].argv == ("sh", "-c", EXPECTED_PCI_RESCAN_SCRIPT)
    assert steps[4].argv[0:2] == ("sh", "-c")
    assert EXPECTED_LSPCI_ENDPOINT_SNIPPET in steps[4].argv[2]
    assert EXPECTED_LSPCI_ENDPOINT_RETRY_SNIPPET in steps[4].argv[2]
    assert "expected PCI endpoint 10ee:9034 after rescan" in steps[4].argv[2]


def test_build_and_program_plan_names_vivado_jtag_and_pcie_steps() -> None:
    config = _bench_config(work_root=Path("/repo/projects/vivado-shell"), vivado_executable="vivado2025.1")

    steps = build_and_program_plan(config)

    assert [step.name for step in steps] == [
        "thunderbolt-hold",
        "vivado-build",
        "jtag-detect",
        "program-volatile",
        "pci-rescan",
        "lspci-endpoint",
    ]
    assert steps[0].argv == (
        "dau-utils-pci-runtime-pm",
        "hold",
        "--pattern",
        "Xilinx",
        "--pattern",
        "10ee:9034",
    )
    assert steps[1].argv == ("vivado2025.1", "-mode", "batch", "-source", "/repo/projects/vivado-shell/project.tcl")
    assert steps[2].argv == ("openFPGALoader", "-c", "digilent_hs2", "--detect")
    assert steps[3].command_line == "openFPGALoader -c digilent_hs2 /repo/projects/vivado-shell/project.runs/impl_1/Top_wrapper.bit"


def test_thunderbolt_power_plans_hold_and_release_runtime_pm() -> None:
    config = _bench_config(work_root=Path("/repo/projects/vivado-shell"))

    hold_step = thunderbolt_hold_plan(config)[0]
    release_step = thunderbolt_release_plan(config)[0]

    assert hold_step.name == "thunderbolt-hold"
    assert hold_step.argv == (
        "dau-utils-pci-runtime-pm",
        "hold",
        "--pattern",
        "Xilinx",
        "--pattern",
        "10ee:9034",
    )
    assert release_step.name == "thunderbolt-release"
    assert release_step.argv == (
        "dau-utils-pci-runtime-pm",
        "release",
        "--pattern",
        "Xilinx",
        "--pattern",
        "10ee:9034",
    )


def test_task_prints_recovery_plan_without_running_privileged_commands() -> None:
    result = _run_plan("recovery", work_root="/repo/projects/vivado-shell")

    lines = result.message.splitlines()
    assert lines[0] == "thunderbolt-hold\tdau-utils-pci-runtime-pm hold --pattern Xilinx --pattern 10ee:9034"
    assert lines[1:4] == [
        # this board fronts the privileged sysfs steps with sudo; the JTAG program runs as the user
        "remove-endpoint\tsudo sh -c 'test ! -e /sys/bus/pci/devices/0000:01:00.0/remove || echo 1 > /sys/bus/pci/devices/0000:01:00.0/remove'",
        "program-volatile\topenFPGALoader -c digilent_hs2 /repo/projects/vivado-shell/project.runs/impl_1/Top_wrapper.bit",
        f"pci-rescan\tsudo sh -c '{EXPECTED_PCI_RESCAN_SCRIPT}'",
    ]
    assert lines[4].startswith("lspci-endpoint\tsh -c ")
    assert EXPECTED_LSPCI_ENDPOINT_SNIPPET in lines[4]


def test_task_prints_thunderbolt_release_plan() -> None:
    result = _run_plan("thunderbolt-release", work_root="/repo/projects/vivado-shell")

    lines = result.message.splitlines()
    assert len(lines) == 1
    assert lines[0] == "thunderbolt-release\tdau-utils-pci-runtime-pm release --pattern Xilinx --pattern 10ee:9034"


def test_local_build_and_program_plan_stages_overlay_programs_and_runs_injected_smoke() -> None:
    config = _bench_config(work_root=Path("/repo/projects/vivado-shell"), vivado_executable="vivado")

    steps = local_build_and_program_plan(
        config,
        dau_core_root=Path("/repo/dau-core"),
        smoke_command="dau-smoke",
    )

    assert [step.name for step in steps] == [
        "thunderbolt-hold",
        "write-dau-overlay",
        "write-vivado-build-script",
        "vivado-overlay-build",
        "jtag-detect",
        "remove-endpoint",
        "program-volatile",
        "pci-rescan",
        "lspci-endpoint",
        "driver-hardware-smoke",
        "thunderbolt-release",
    ]
    assert "base64 -d > /repo/projects/vivado-shell/scripts/dau_overlay.tcl" in steps[1].argv[2]
    assert "base64 -d > /repo/projects/vivado-shell/scripts/dau_build.tcl" in steps[2].argv[2]
    assert steps[3].argv[0:2] == ("bash", "-lc")
    assert "cd /repo/projects/vivado-shell" in steps[3].argv[2]
    assert ". /opt" not in steps[3].argv[2]  # no host names a settings path by default
    assert "vivado -mode batch -source project.tcl" not in steps[3].argv[2]
    assert "vivado -mode batch -source scripts/dau_overlay.tcl" in steps[3].argv[2]
    assert "rm -f Top.v" in steps[3].argv[2]
    assert "vivado -mode batch -source scripts/dau_build.tcl" in steps[3].argv[2]
    assert "scripts/build.tcl" not in steps[3].argv[2]
    assert EXPECTED_PCI_RESCAN_SCRIPT in steps[7].argv[2]
    assert EXPECTED_LSPCI_ENDPOINT_SNIPPET in steps[8].argv[2]
    assert steps[9].argv == ("sh", "-c", "dau-smoke")


def test_local_build_and_program_plan_omits_smoke_step_without_a_command() -> None:
    config = _bench_config(work_root=Path("/repo/projects/vivado-shell"), vivado_executable="vivado")

    steps = local_build_and_program_plan(config, dau_core_root=Path("/repo/dau-core"))

    assert [step.name for step in steps] == [
        "thunderbolt-hold",
        "write-dau-overlay",
        "write-vivado-build-script",
        "vivado-overlay-build",
        "jtag-detect",
        "remove-endpoint",
        "program-volatile",
        "pci-rescan",
        "lspci-endpoint",
        "thunderbolt-release",
    ]


def test_local_build_and_program_plan_can_stage_shell_seed_before_overlay() -> None:
    config = _bench_config(work_root=Path("/repo/dau-build/outputs/vivado"), vivado_executable="vivado")

    steps = local_build_and_program_plan(
        config,
        source_shell_root=Path("/repo/reference/vivado-shell"),
        dau_core_root=Path("/repo/dau-core"),
    )

    assert [step.name for step in steps][0:5] == [
        "stage-shell",
        "thunderbolt-hold",
        "write-dau-overlay",
        "write-vivado-build-script",
        "vivado-overlay-build",
    ]
    assert "/repo/reference/vivado-shell/ /repo/dau-build/outputs/vivado/" in steps[0].argv[2]
    assert "base64 -d > /repo/dau-build/outputs/vivado/scripts/dau_overlay.tcl" in steps[2].argv[2]
    assert "base64 -d > /repo/dau-build/outputs/vivado/scripts/dau_build.tcl" in steps[3].argv[2]
    assert "cd /repo/dau-build/outputs/vivado" in steps[4].argv[2]


def test_validate_bitstream_plan_programs_existing_bitstream_without_vivado() -> None:
    config = _bench_config(
        work_root=Path("/repo/projects/vivado-shell"),
        bitstream_path=Path("artifacts/candidate.bit"),
        vivado_executable="vivado",
    )

    steps = validate_bitstream_plan(config, smoke_command="dau-smoke")

    assert [step.name for step in steps] == [
        "thunderbolt-hold",
        "jtag-detect",
        "remove-endpoint",
        "program-volatile",
        "pci-rescan",
        "lspci-endpoint",
        "driver-hardware-smoke",
        "thunderbolt-release",
    ]
    assert steps[3].argv == ("openFPGALoader", "-c", "digilent_hs2", "/repo/projects/vivado-shell/artifacts/candidate.bit")
    assert steps[6].argv == ("sh", "-c", "dau-smoke")
    assert all(step.name != "vivado-overlay-build" for step in steps)
    assert all(step.argv[0] != "vivado" for step in steps)
    assert all("dau_overlay" not in step.command_line for step in steps)


def test_validate_bitstream_plan_omits_smoke_step_without_a_command() -> None:
    config = _bench_config(work_root=Path("/repo/projects/vivado-shell"))

    steps = validate_bitstream_plan(config)

    assert [step.name for step in steps] == [
        "thunderbolt-hold",
        "jtag-detect",
        "remove-endpoint",
        "program-volatile",
        "pci-rescan",
        "lspci-endpoint",
        "thunderbolt-release",
    ]


def test_stage_vivado_overlay_plan_writes_backend_artifacts_without_running_vivado() -> None:
    config = HardwareToolchainConfig(work_root=Path("/repo/projects/vivado-shell"), vivado_executable="vivado")

    steps = stage_vivado_overlay_plan(
        config,
        platform="vivado-xdma",
        shell="xdma-shell",
        register_map_version="0.3",
        dau_core_root=Path("/repo/dau-core"),
    )

    assert [step.name for step in steps] == ["write-dau-overlay", "write-dau-manifest", "write-vivado-build-script", "write-vivado-command-plan"]
    assert steps[0].argv[0:2] == ("sh", "-c")
    assert "base64 -d > /repo/projects/vivado-shell/scripts/dau_overlay.tcl" in steps[0].argv[2]
    assert "base64 -d > /repo/projects/vivado-shell/dau-vivado.manifest" in steps[1].argv[2]
    assert "base64 -d > /repo/projects/vivado-shell/scripts/dau_build.tcl" in steps[2].argv[2]
    assert "base64 -d > /repo/projects/vivado-shell/dau-vivado.plan" in steps[3].argv[2]
    assert all(not step.name.startswith("vivado") for step in steps)


def test_stage_vivado_overlay_plan_can_stage_shell_seed_into_workdir() -> None:
    config = HardwareToolchainConfig(work_root=Path("/repo/dau-build/outputs/vivado"), vivado_executable="vivado")

    steps = stage_vivado_overlay_plan(
        config,
        platform="vivado-xdma",
        shell="xdma-shell",
        register_map_version="0.3",
        source_shell_root=Path("/repo/reference/vivado-shell"),
        dau_core_root=Path("/repo/dau-core"),
    )

    assert [step.name for step in steps] == [
        "stage-shell",
        "write-dau-overlay",
        "write-dau-manifest",
        "write-vivado-build-script",
        "write-vivado-command-plan",
    ]
    assert "/repo/reference/vivado-shell/ /repo/dau-build/outputs/vivado/" in steps[0].argv[2]
    assert "base64 -d > /repo/dau-build/outputs/vivado/scripts/dau_overlay.tcl" in steps[1].argv[2]


def test_stage_vivado_overlay_plan_emits_structured_backend_artifacts() -> None:
    config = HardwareToolchainConfig(
        work_root=Path("/repo/dau-build/outputs/vivado"),
        bitstream_path=Path("artifacts/dau-ci.bit"),
        vivado_executable="vivado2025.1",
    )

    steps = stage_vivado_overlay_plan(
        config,
        register_map_version="0.3",
        dau_core_root=Path("/repo/dau-core"),
        artifact_stem="dau-ci",
        platform="vivado-xdma",
        shell="seeded-xdma",
        operator_set=("identity", "sum_i64"),
        stream_protocol_version="0.2",
        vivado_settings=Path("/tools/Vivado/settings64.sh"),
    )

    assert [step.name for step in steps] == ["write-dau-overlay", "write-dau-manifest", "write-vivado-build-script", "write-vivado-command-plan"]
    assert "base64 -d > /repo/dau-build/outputs/vivado/dau-ci.manifest" in steps[1].argv[2]
    assert "base64 -d > /repo/dau-build/outputs/vivado/scripts/dau_build.tcl" in steps[2].argv[2]
    assert "base64 -d > /repo/dau-build/outputs/vivado/dau-ci.plan" in steps[3].argv[2]
    manifest = dict(line.split("=", 1) for line in _decode_write_text_step_source(steps[1]).splitlines())
    assert manifest["platform"] == "vivado-xdma"
    assert manifest["shell"] == "seeded-xdma"
    assert manifest["operator_set"] == "identity,sum_i64"
    assert manifest["stream_protocol_version"] == "0.2"
    assert manifest["bitstream"] == "artifacts/dau-ci.bit"
    assert manifest["manifest"] == "dau-ci.manifest"
    assert manifest["command_plan"] == "dau-ci.plan"
    assert manifest["build_tcl"] == "scripts/dau_build.tcl"
    build_tcl = _decode_write_text_step_source(steps[2])
    assert "foreach lane" not in build_tcl  # no injected definition, no placements
    assert "file copy -force $default_bitstream_path $expected_bitstream_path" in build_tcl
    assert 'report_utilization -file "reports/dau_utilization.rpt"' in build_tcl
    assert 'report_timing_summary -file "reports/dau_timing_summary.rpt"' in build_tcl
    assert 'puts $manifest_file "build_status=built"' in build_tcl
    command_plan = _decode_write_text_step_source(steps[3])
    assert "cd /repo/dau-build/outputs/vivado" in command_plan
    assert "vivado2025.1 -mode batch -source scripts/dau_overlay.tcl" in command_plan
    assert "vivado2025.1 -mode batch -source scripts/dau_build.tcl" in command_plan
    assert "scripts/build.tcl" not in command_plan


def test_stage_vivado_project_plan_writes_project_and_backend_artifacts_without_vivado() -> None:
    config = HardwareToolchainConfig(
        work_root=Path("/repo/dau-build/outputs/vivado"),
        bitstream_path=Path("artifacts/dau-ci.bit"),
        vivado_executable="vivado2025.1",
    )

    steps = stage_vivado_project_plan(
        config,
        register_map_version="0.3",
        source_shell_root=Path("/repo/projects/vivado-shell"),
        dau_core_root=Path("/repo/dau-core"),
        dau_driver_root=Path("/repo/dau-driver"),
        dau_utils_root=Path("/repo/dau-utils"),
        artifact_stem="dau-ci",
        platform="vivado-xdma",
        shell="seeded-xdma",
        operator_set=("identity", "sum_i64"),
        stream_protocol_version="0.2",
        overlay_tcl=Path("scripts/dau_ci_overlay.tcl"),
        vivado_settings=Path("/tools/Vivado/settings64.sh"),
    )

    assert [step.name for step in steps] == [
        "stage-shell",
        "write-vivado-project-manifest",
        "write-dau-overlay",
        "write-dau-manifest",
        "write-vivado-build-script",
        "write-vivado-command-plan",
    ]
    assert "/repo/projects/vivado-shell/ /repo/dau-build/outputs/vivado/" in steps[0].argv[2]
    assert "base64 -d > /repo/dau-build/outputs/vivado/dau-ci.project" in steps[1].argv[2]
    assert "base64 -d > /repo/dau-build/outputs/vivado/scripts/dau_ci_overlay.tcl" in steps[2].argv[2]
    assert "base64 -d > /repo/dau-build/outputs/vivado/dau-ci.manifest" in steps[3].argv[2]
    assert "base64 -d > /repo/dau-build/outputs/vivado/scripts/dau_build.tcl" in steps[4].argv[2]
    assert "base64 -d > /repo/dau-build/outputs/vivado/dau-ci.plan" in steps[5].argv[2]
    project_manifest = dict(line.split("=", 1) for line in _decode_write_text_step_source(steps[1]).splitlines())
    assert project_manifest["source_shell_root"] == "/repo/projects/vivado-shell"
    assert project_manifest["work_root"] == "/repo/dau-build/outputs/vivado"
    assert project_manifest["backend_manifest"] == "dau-ci.manifest"
    assert project_manifest["backend_command_plan"] == "dau-ci.plan"
    assert "stage-vivado-overlay" in project_manifest["stage_command"]
    assert "build-vivado-artifacts" in project_manifest["build_command"]
    assert "validate-vivado-artifacts" in project_manifest["validate_command"]
    assert all(not step.name.startswith("vivado") for step in steps)


def test_dau_overlay_manifest_records_backend_contract() -> None:
    manifest = dict(dau_overlay_manifest(Path("/repo/dau-core/dau_core/hdl"), overlay_definition=_dpv1_overlay_definition()))

    assert {
        "backend": "dau_build.vivado_backend.vivado_overlay",
        "dau_identity_registers_sv": "/repo/dau-core/dau_core/hdl/dau_identity_registers.sv",
        "dau_identity_axil_v": "/repo/dau-core/dau_core/hdl/dau_identity_axil.v",
        "dau_identity_axil_sv_legacy": "/repo/dau-core/dau_core/hdl/dau_identity_axil.sv",
        "dau_identity_axil_cell": "dau_identity_axil_0",
        "spi_ss_i_tieoff": "dau_spi_ss_i_tieoff",
        "register_window_offset": "0x00001000",
        "overlay": "scripts/dau_overlay.tcl",
        "bitstream": "project.runs/impl_1/Top_wrapper.bit",
    }.items() <= manifest.items()
    assert manifest["job_control_offset"] == "0x00000050"
    assert manifest["job_status_offset"] == "0x00000054"
    assert manifest["input_buffer_address"] == "0x0000000000000000"
    assert manifest["output_buffer_address"] == "0x0000000000100000"
    assert dau_overlay_manifest_text(Path("/repo/dau-core/dau_core/hdl")).splitlines()[0] == "backend=dau_build.vivado_backend.vivado_overlay"


def test_flash_plan_routes_through_the_platform_programmer() -> None:
    # a flash board flashes through the Vivado hw_server path (byte-identical
    # to the pre-adapter flash step)
    flash_config = _bench_config(
        work_root=Path("/repo/projects/vivado-shell"), vivado_executable="vivado", default_programmer=VivadoHwServerProgrammer()
    )
    steps = flash_plan(flash_config)
    assert [step.name for step in steps] == ["thunderbolt-hold", "flash", "thunderbolt-release"]
    assert steps[1].argv[0:2] == ("bash", "-lc")
    assert "cd /repo/projects/vivado-shell" in steps[1].argv[2]
    assert ". /opt" not in steps[1].argv[2]
    assert "vivado -mode batch -source scripts/flash.tcl" in steps[1].argv[2]

    # a JTAG board flashes persistently through openFPGALoader (-f)
    jtag_config = _bench_config(work_root=Path("/repo/projects/vivado-shell"))
    jtag_steps = flash_plan(jtag_config)
    program = {step.name: step for step in jtag_steps}["program-persistent"]
    assert program.argv == (
        "openFPGALoader",
        "-c",
        "digilent_hs2",
        "-f",
        "/repo/projects/vivado-shell/project.runs/impl_1/Top_wrapper.bit",
    )


def test_task_local_build_can_stage_shell_before_overlay() -> None:
    result = _run_plan(
        "local-build-and-program",
        plan_fields=[
            "plan.source_shell_root=/repo/reference/vivado-shell",
            "plan.dau_core_root=/repo/dau-core",
        ],
        work_root="/repo/dau-build/outputs/vivado",
    )

    lines = result.message.splitlines()
    assert len(lines) == 11
    assert lines[0].startswith("stage-shell\tsh -c ")
    assert lines[2].startswith("write-dau-overlay\tsh -c ")
    assert lines[3].startswith("write-vivado-build-script\tsh -c ")


def test_task_prints_local_build_and_program_plan() -> None:
    result = _run_plan(
        "local-build-and-program",
        plan_fields=["plan.dau_core_root=/repo/dau-core", "plan.smoke_command=dau-smoke"],
        work_root="/repo/projects/vivado-shell",
    )

    lines = result.message.splitlines()
    assert len(lines) == 11
    assert lines[0].startswith("thunderbolt-hold\tdau-utils-pci-runtime-pm hold ")
    assert lines[1].startswith("write-dau-overlay\tsh -c ")
    assert lines[2].startswith("write-vivado-build-script\tsh -c ")
    assert lines[3].startswith("vivado-overlay-build\tbash -lc ")
    assert lines[9] == "driver-hardware-smoke\tsh -c dau-smoke"
    assert lines[10].startswith("thunderbolt-release\tdau-utils-pci-runtime-pm release ")


def test_task_prints_validate_bitstream_plan_without_vivado(tmp_path: Path) -> None:
    manifest_path, snapshot = _built_manifest(tmp_path)
    result = _run_plan(
        "validate-bitstream",
        plan_fields=["plan.smoke_command=dau-smoke"],
        work_root=str(tmp_path / "work"),
        manifest=str(manifest_path),
    )

    lines = result.message.splitlines()
    assert len(lines) == 8
    assert lines[0].startswith("thunderbolt-hold\tdau-utils-pci-runtime-pm hold ")
    # the plan programs the digest-named snapshot of the manifest's verified bitstream
    assert lines[3] == f"program-volatile\topenFPGALoader -c digilent_hs2 {snapshot}"
    assert not snapshot.exists()  # plan mode touches nothing; execute writes it
    assert lines[6] == "driver-hardware-smoke\tsh -c dau-smoke"
    assert lines[7].startswith("thunderbolt-release\tdau-utils-pci-runtime-pm release ")
    assert all("vivado" not in line.lower() for line in lines)


def test_a_programming_plan_refuses_a_raw_bitstream_and_a_missing_manifest(tmp_path: Path) -> None:
    for plan in ("validate-bitstream", "sram-program", "flash"):
        with pytest.raises(BuildStepError, match="from a built manifest"):
            _run_plan(plan, work_root=str(tmp_path), bitstream="/tmp/candidate.bit")
        with pytest.raises(BuildStepError, match="programs a bitstream"):
            _run_plan(plan, work_root=str(tmp_path))


def test_a_manifest_that_is_not_built_is_not_programmable(tmp_path: Path) -> None:
    manifest_path, _ = _built_manifest(tmp_path)
    text = manifest_path.read_text().replace("build_status: built", "build_status: timing-failed")
    manifest_path.write_text(text)
    with pytest.raises(BuildStepError, match="not programmable.*not built"):
        _run_plan("sram-program", work_root=str(tmp_path / "work"), manifest=str(manifest_path))


@pytest.mark.parametrize("wns_ns", [None, -0.348, float("nan"), float("inf")])
def test_a_built_manifest_without_closed_timing_is_not_programmable(tmp_path: Path, wns_ns) -> None:
    """The flash gate reads the metadata through the build record, so a
    manifest that says built but carries no slack, a negative one or a
    non-finite one is refused, the same as the publisher refuses it."""
    import yaml

    manifest_path, _ = _built_manifest(tmp_path)
    document = yaml.safe_load(manifest_path.read_text())
    assert document["metadata"]["build_status"] == "built"
    if wns_ns is None:
        del document["metadata"]["wns_ns"]
    else:
        document["metadata"]["wns_ns"] = wns_ns
    manifest_path.write_text(yaml.safe_dump(document))
    with pytest.raises(BuildStepError, match="(?s)not programmable.*wns_ns"):
        _run_plan("sram-program", work_root=str(tmp_path / "work"), manifest=str(manifest_path))


def test_recovery_takes_a_raw_bitstream(tmp_path: Path) -> None:
    result = _run_plan("recovery", work_root=str(tmp_path), bitstream="/srv/fallback/top.bit")
    assert any(line.endswith("/srv/fallback/top.bit") for line in result.message.splitlines())


def test_task_execute_runs_plan_steps_in_order(monkeypatch) -> None:
    calls = []

    class Completed:
        returncode = 0

    def fake_run(argv, check=False):
        calls.append(tuple(argv))
        return Completed()

    monkeypatch.setattr(hardware_plan.subprocess, "run", fake_run)

    _run_plan("thunderbolt-release", work_root="/repo/projects/vivado-shell", execute=True)

    assert calls == [
        (
            "dau-utils-pci-runtime-pm",
            "release",
            "--pattern",
            "Xilinx",
            "--pattern",
            "10ee:9034",
        )
    ]


def test_cli_execute_releases_runtime_pm_after_failed_local_plan_step(monkeypatch) -> None:
    calls = []
    return_codes = [0, 23, 0]

    class Completed:
        def __init__(self, returncode: int) -> None:
            self.returncode = returncode

    def fake_run(argv, check=False):
        calls.append(tuple(argv))
        return Completed(return_codes[len(calls) - 1])

    monkeypatch.setattr(hardware_plan.shutil, "which", lambda executable: f"/resolved/{executable}")
    monkeypatch.setattr(hardware_plan.subprocess, "run", fake_run)

    with pytest.raises(BuildStepError, match="exit code 23"):
        _run_plan(
            "local-build-and-program",
            plan_fields=["plan.dau_core_root=/repo/dau-core"],
            work_root="/repo/projects/vivado-shell",
            execute=True,
        )

    assert len(calls) == 3
    assert calls[0][1] == "hold"
    assert calls[1][0:2] == ("sh", "-c")
    assert calls[2][1] == "release"


def test_dau_overlay_tcl_imports_core_identity_hdl_and_writes_manifest(tmp_path: Path) -> None:
    source = dau_overlay_tcl(Path("/repo/dau-core/dau_core/hdl"), overlay_definition=_dpv1_overlay_definition())

    assert 'set dau_identity_registers_sv [file normalize "/repo/dau-core/dau_core/hdl/dau_identity_registers.sv"]' in source
    assert 'set dau_identity_axil_v [file normalize "/repo/dau-core/dau_core/hdl/dau_identity_axil.v"]' in source
    assert 'set dau_identity_axil_sv_legacy [file normalize "/repo/dau-core/dau_core/hdl/dau_identity_axil.sv"]' in source
    assert "set stale_dau_axil_source [get_files -quiet $dau_identity_axil_sv_legacy]" in source
    assert "remove_files $stale_dau_axil_source" in source
    assert "set locked_dau_ips [get_ips -quiet -filter {IS_LOCKED == 1}]" in source
    assert "upgrade_ip $locked_dau_ips" in source
    assert "foreach dau_hdl_source [list $dau_identity_registers_sv $dau_identity_axil_v]" in source
    assert "add_files -norecurse -fileset sources_1 $dau_hdl_source" in source
    assert "set_property file_type SystemVerilog [get_files $dau_identity_registers_sv]" in source
    assert "set_property file_type Verilog [get_files $dau_identity_axil_v]" in source
    assert 'puts $manifest_file "dau_identity_registers_sv=$dau_identity_registers_sv"' in source
    assert 'puts $manifest_file "dau_identity_axil_v=$dau_identity_axil_v"' in source
    assert "set dau_identity_ooc_runs [get_runs -quiet *dau_identity_axil*]" in source
    assert "reset_run $dau_identity_ooc_runs" in source
    assert 'puts $manifest_file "dau_identity_ooc_runs=$dau_identity_ooc_runs"' in source
    assert "save_project" not in source

    overlay_path = write_dau_overlay_tcl(tmp_path / "scripts" / "dau_overlay.tcl", dau_core_hdl_root=Path("/repo/dau-core/dau_core/hdl"))

    assert overlay_path == tmp_path / "scripts" / "dau_overlay.tcl"
    # the write helper stages the overlay-less default (no injected payload)
    assert overlay_path.read_text() == dau_overlay_tcl(Path("/repo/dau-core/dau_core/hdl"))


def test_dau_overlay_tcl_wires_axi_lite_identity_block_at_existing_register_window() -> None:
    source = dau_overlay_tcl(Path("/repo/dau-core/dau_core/hdl"), overlay_definition=_dpv1_overlay_definition())

    assert "open_bd_design [get_files project.srcs/sources_1/bd/Top/Top.bd]" in source
    assert "foreach cell_name {dau_identity_axil_0 axi_gpio_0 Model Version}" in source
    assert "delete_bd_objs $old_cell" in source
    assert "create_bd_cell -type module -reference dau_identity_axil dau_identity_axil_0" in source
    assert "connect_bd_intf_net -intf_net axi_interconnect_0_M00_AXI" in source
    assert "[get_bd_intf_pins axi_interconnect_0/M00_AXI] [get_bd_intf_pins dau_identity_axil_0/S_AXI]" in source
    assert "connect_bd_net -net S00_ACLK_1 [get_bd_pins xdma_0/axi_aclk] [get_bd_pins dau_identity_axil_0/s_axi_aclk]" in source
    assert "connect_bd_net -net S00_ARESETN_1 [get_bd_pins xdma_0/axi_aresetn] [get_bd_pins dau_identity_axil_0/s_axi_aresetn]" in source
    assert "assign_bd_address -offset 0x00001000 -range 0x00001000" in source
    assert "dau_identity_axil_0/S_AXI" in source


def test_dau_overlay_tcl_regenerates_wrapper_and_pins_top_module() -> None:
    source = dau_overlay_tcl(Path("/repo/dau-core/dau_core/hdl"), overlay_definition=_dpv1_overlay_definition())

    assert "set wrapper_path [make_wrapper -files [get_files project.srcs/sources_1/bd/Top/Top.bd] -top]" in source
    assert "add_files -norecurse -fileset sources_1 $wrapper_path" in source
    assert 'set_property -name "top" -value "Top_wrapper" -objects [get_filesets sources_1]' in source
    assert "update_compile_order -fileset sources_1" in source


def test_dau_overlay_tcl_ties_off_upgraded_quad_spi_ss_input() -> None:
    source = dau_overlay_tcl(Path("/repo/dau-core/dau_core/hdl"), overlay_definition=_dpv1_overlay_definition())

    assert "set spi_ss_i_pin [get_bd_pins -quiet axi_quad_spi_0/ss_i]" in source
    assert "create_bd_cell -type ip -vlnv xilinx.com:ip:xlconstant:1.1 dau_spi_ss_i_tieoff" in source
    assert "CONFIG.CONST_WIDTH {1} CONFIG.CONST_VAL {0}" in source
    assert "connect_bd_net -net dau_spi_ss_i_tieoff_dout" in source
    assert 'puts $manifest_file "spi_ss_i_tieoff=dau_spi_ss_i_tieoff"' in source


def test_vivado_invocation_is_validated_at_model_construction(tmp_path: Path) -> None:
    # config models are pydantic: an unsupported invocation must fail at
    # construction, not survive into manifests/command plans
    import pydantic

    from dau_build.vivado_backend import VivadoProjectGenerationRequest

    with pytest.raises(pydantic.ValidationError):
        HardwareToolchainConfig(work_root=tmp_path, vivado_invocation="bogus")  # ty: ignore[invalid-argument-type]  # deliberately invalid: the test is that it is refused
    with pytest.raises(pydantic.ValidationError):
        VivadoBackendRequest(
            platform="vivado-xdma",
            shell="xdma-shell",
            register_map_version="0.3",
            dau_core_hdl_root=tmp_path,
            build_root=tmp_path,
            vivado_invocation="bogus",  # ty: ignore[invalid-argument-type]  # deliberately invalid: the test is that it is refused
        )
    with pytest.raises(pydantic.ValidationError):
        VivadoProjectGenerationRequest(
            platform="vivado-xdma",
            shell="xdma-shell",
            register_map_version="0.3",
            source_shell_root=tmp_path,
            work_root=tmp_path,
            dau_core_root=tmp_path,
            dau_driver_root=tmp_path,
            vivado_invocation="bogus",  # ty: ignore[invalid-argument-type]  # deliberately invalid: the test is that it is refused
        )


def _acme_overlay_definition() -> vivado_backend.VivadoOverlayDefinition:
    return vivado_backend.VivadoOverlayDefinition(
        hdl_source_vars=(("acme_registers_sv", "acme_registers.sv"),),
        source_management_tcl="add_files -norecurse -fileset sources_1 $acme_registers_sv",
        bd_overlay_tcl='puts "acme bd overlay"',
        runtime_manifest_entries=(("acme_registers_sv", "$acme_registers_sv"),),
        static_manifest_items=(("acme_cell", "acme_0"),),
        lane_placements=(("Top_i/gt0", "GTPE2_CHANNEL_X0Y1"),),
    )


def test_undefined_overlay_definition_renders_overlay_less_texts() -> None:
    # dau-build packages no overlay payload: with no injected definition the
    # staged texts carry no HDL grafts, no BD edit, and no lane placements
    # (the smoke_command:null pattern), identical to an empty definition
    hdl_root = Path("/repo/dau-core/dau_core/hdl")
    empty = vivado_backend.VivadoOverlayDefinition()

    source = dau_overlay_tcl(hdl_root)
    assert source == dau_overlay_tcl(hdl_root, overlay_definition=empty)
    assert "dau_identity" not in source
    manifest = dict(dau_overlay_manifest(hdl_root))
    assert dau_overlay_manifest(hdl_root) == dau_overlay_manifest(hdl_root, overlay_definition=empty)
    assert "dau_identity_registers_sv" not in manifest
    assert vivado_backend.vivado_build_tcl() == vivado_backend.vivado_build_tcl(lane_placements=())
    assert "foreach lane" not in vivado_backend.vivado_build_tcl()


def test_no_packaged_overlay_payload_remains_in_source() -> None:
    # the payload is kept by its owner (the dau integration package);
    # public dau-build carries neither the default nor its Tcl fragments
    assert not hasattr(vivado_backend, "DEFAULT_OVERLAY_DEFINITION")
    source = Path(vivado_backend.__file__).read_text()
    for fragment in ("dau_identity_axil_0", "GTPE2_CHANNEL", "dau_spi_ss_i_tieoff"):
        assert fragment not in source


def test_injected_overlay_definition_drives_overlay_tcl_and_manifest() -> None:
    definition = _acme_overlay_definition()
    hdl_root = Path("/repo/acme/hdl")

    source = dau_overlay_tcl(hdl_root, overlay_definition=definition)

    assert 'set acme_registers_sv [file normalize "/repo/acme/hdl/acme_registers.sv"]' in source
    assert "add_files -norecurse -fileset sources_1 $acme_registers_sv" in source
    assert 'puts "acme bd overlay"' in source
    assert 'puts $manifest_file "acme_registers_sv=$acme_registers_sv"' in source
    assert "open_project project.xpr" in source
    assert "update_compile_order -fileset sources_1" in source
    assert "dau_identity" not in source

    manifest = dict(dau_overlay_manifest(hdl_root, overlay_definition=definition))

    assert manifest["acme_registers_sv"] == "/repo/acme/hdl/acme_registers.sv"
    assert manifest["acme_cell"] == "acme_0"
    assert manifest["backend"] == "dau_build.vivado_backend.vivado_overlay"
    assert "dau_identity_registers_sv" not in manifest


def test_injected_lane_placements_drive_the_build_tcl_placement_block() -> None:
    text = vivado_backend.vivado_build_tcl(lane_placements=(("Top_i/gt0", "GTPE2_CHANNEL_X0Y1"),))

    assert "foreach lane [list     [list {Top_i/gt0} GTPE2_CHANNEL_X0Y1] ] {" in text
    assert "pipe_lane" not in text


def test_empty_lane_placements_omit_the_placement_block() -> None:
    text = vivado_backend.vivado_build_tcl(lane_placements=())

    assert "foreach lane" not in text
    assert "open_run synth_1\n\nlaunch_runs impl_1" in text


def test_backend_request_overlay_definition_threads_into_generated_artifacts(tmp_path: Path) -> None:
    definition = _acme_overlay_definition()
    request = VivadoBackendRequest(
        platform="vivado-xdma",
        shell="xdma-shell",
        register_map_version="0.3",
        dau_core_hdl_root=Path("/repo/acme/hdl"),
        build_root=tmp_path,
        overlay_definition=definition,
    )

    artifacts = generate_vivado_backend_artifacts(request)

    assert 'set acme_registers_sv [file normalize "/repo/acme/hdl/acme_registers.sv"]' in artifacts.overlay_tcl_text
    assert "[list {Top_i/gt0} GTPE2_CHANNEL_X0Y1]" in artifacts.build_tcl_text
    assert "acme_cell=acme_0" in artifacts.manifest_text
    assert "dau_identity" not in artifacts.overlay_tcl_text


def test_project_request_forwards_the_overlay_definition_to_the_backend(tmp_path: Path) -> None:
    definition = _acme_overlay_definition()
    request = VivadoProjectGenerationRequest(
        platform="vivado-xdma",
        shell="xdma-shell",
        register_map_version="0.3",
        source_shell_root=Path("/repo/projects/nite"),
        work_root=tmp_path,
        dau_core_root=Path("/repo/acme"),
        dau_driver_root=Path("/repo/dau-driver"),
        overlay_definition=definition,
    )

    assert request.backend_request.overlay_definition == definition


def _decoded_write_step_payload(step) -> str:
    tokens = shlex.split(step.argv[2])
    payload = tokens[tokens.index("printf") + 2]
    return base64.b64decode(payload).decode("utf-8")


def test_stage_vivado_overlay_plan_stages_the_injected_definition(tmp_path: Path) -> None:
    definition = _acme_overlay_definition()
    config = HardwareToolchainConfig(work_root=tmp_path)

    steps = stage_vivado_overlay_plan(
        config,
        platform="vivado-xdma",
        shell="xdma-shell",
        register_map_version="0.3",
        dau_core_root=Path("/repo/acme"),
        overlay_definition=definition,
    )

    overlay_source = _decoded_write_step_payload(next(step for step in steps if step.name == "write-dau-overlay"))
    build_source = _decoded_write_step_payload(next(step for step in steps if step.name == "write-vivado-build-script"))
    manifest_source = _decoded_write_step_payload(next(step for step in steps if step.name == "write-dau-manifest"))

    assert 'puts "acme bd overlay"' in overlay_source
    assert "[list {Top_i/gt0} GTPE2_CHANNEL_X0Y1]" in build_source
    assert "acme_cell=acme_0" in manifest_source
    assert "dau_identity" not in overlay_source


def test_local_build_and_program_plan_honors_the_injected_definition(tmp_path: Path) -> None:
    definition = _acme_overlay_definition()
    config = _bench_config(work_root=tmp_path)

    steps = local_build_and_program_plan(config, dau_core_root=Path("/repo/acme"), overlay_definition=definition)

    overlay_source = _decoded_write_step_payload(next(step for step in steps if step.name == "write-dau-overlay"))
    build_source = _decoded_write_step_payload(next(step for step in steps if step.name == "write-vivado-build-script"))

    assert 'set acme_registers_sv [file normalize "/repo/acme/dau_core/hdl/acme_registers.sv"]' in overlay_source
    assert "[list {Top_i/gt0} GTPE2_CHANNEL_X0Y1]" in build_source
    assert "pipe_lane" not in build_source


def test_project_manifest_records_and_guards_an_injected_definition(tmp_path: Path) -> None:
    definition = _acme_overlay_definition()
    request_kwargs: dict[str, Any] = {
        "register_map_version": "0.3",
        "platform": "vivado-xdma",
        "shell": "xdma-shell",
        "source_shell_root": Path("/repo/projects/nite"),
        "work_root": tmp_path,
        "dau_core_root": Path("/repo/acme"),
        "dau_driver_root": Path("/repo/dau-driver"),
    }

    injected = dict(
        vivado_backend.vivado_project_generation_manifest(VivadoProjectGenerationRequest(**request_kwargs, overlay_definition=definition)).items()
    )
    default = dict(vivado_backend.vivado_project_generation_manifest(VivadoProjectGenerationRequest(**request_kwargs)).items())

    assert injected["overlay_definition"] == "injected"
    # replaying the recorded command must demand the definition instead of
    # silently re-staging the packaged default overlay
    assert "model.overlay_definition='???'" in shlex.split(injected["stage_command"])
    assert "overlay_definition" not in default
    assert "overlay_definition" not in default["stage_command"]


def test_project_command_validation_requires_the_injected_definition_marker(tmp_path: Path) -> None:
    definition = _acme_overlay_definition()
    request = VivadoProjectGenerationRequest(
        platform="vivado-xdma",
        shell="xdma-shell",
        register_map_version="0.3",
        source_shell_root=Path("/repo/projects/nite"),
        work_root=tmp_path,
        dau_core_root=Path("/repo/acme"),
        dau_driver_root=Path("/repo/dau-driver"),
        overlay_definition=definition,
    )
    project_manifest = vivado_backend.vivado_project_generation_manifest(request)
    manifest_path = request.backend_request.resolved_manifest_path
    command_plan_path = request.backend_request.resolved_command_plan_path

    marked = vivado_backend._validate_project_manifest_commands(
        project_manifest=project_manifest,
        manifest_path=manifest_path,
        command_plan_path=command_plan_path,
    )
    assert marked == ()

    # a stage_command silently rebuilt without the marker fails validation
    tokens = shlex.split(project_manifest.stage_command)
    tokens.remove("model.overlay_definition='???'")
    project_manifest = project_manifest.model_copy(update={"stage_command": shlex.join(tokens)})
    stripped = vivado_backend._validate_project_manifest_commands(
        project_manifest=project_manifest,
        manifest_path=manifest_path,
        command_plan_path=command_plan_path,
    )
    assert any("model.overlay_definition missing" in error for error in stripped)


def test_toolchain_config_composes_from_platform_host_access() -> None:
    from dau_build.tests.platform_fixtures import probe_platform

    # the board's host_access config reproduces the proven bench facts exactly
    # (spi_boot_buswidth and the part ride the platform, not host_access —
    # supplied here; the board also fronts its privileged PCIe steps with sudo)
    assert HardwareToolchainConfig.for_platform(probe_platform(), work_root=Path("/w")) == _bench_config(
        work_root=Path("/w"), spi_boot_buswidth=4, fpga_part="xc7k325tffg676-2", privilege_prefix=("sudo",)
    )

    # a board with different access data changes the plans through config alone
    other = probe_platform()
    assert other.host_access is not None
    other = other.model_copy(
        update={
            "host_access": other.host_access.model_copy(
                update={
                    "pci_id": "10ee:9038",
                    "endpoint_bdf": "0000:65:00.0",
                    "rescan_bdfs": ("0000:64:00.0",),
                    "runtime_pm_patterns": ("Acme",),
                    "jtag_cable": "ft4232",
                }
            )
        }
    )
    config = HardwareToolchainConfig.for_platform(other, work_root=Path("/w"))
    steps = recovery_plan(config)
    by_name = {step.name: step for step in steps}
    assert by_name["thunderbolt-hold"].argv == ("dau-utils-pci-runtime-pm", "hold", "--pattern", "Acme")
    # privileged steps are sudo-fronted (prefix-agnostic: check the rendered line)
    assert "0000:65:00.0/remove" in by_name["remove-endpoint"].command_line
    assert by_name["program-volatile"].argv[1:3] == ("-c", "ft4232")
    assert "0000:64:00.0" in by_name["pci-rescan"].command_line
    assert "0000:00:1c.4" not in by_name["pci-rescan"].command_line
    assert "lspci -Dnn -d 10ee:9038" in by_name["lspci-endpoint"].argv[2]
    assert "0000:64:00.0" in by_name["lspci-endpoint"].argv[2]

    # host access is not a toolchain argument: it changes only through the platform
    with pytest.raises(TypeError, match="jtag_cable"):
        HardwareToolchainConfig.for_platform(other, work_root=Path("/w"), jtag_cable="digilent_hs2")


def test_openfpgaloader_programmer_reproduces_prior_steps() -> None:
    from dau_build.hardware_plan import jtag_detect_step, program_volatile_step
    from dau_build.programmers import OpenFpgaLoaderProgrammer

    config = _bench_config(work_root=Path("/repo/projects/vivado-shell"))
    # the jtag default composes the openFPGALoader adapter
    assert isinstance(config.resolve_programmer(), OpenFpgaLoaderProgrammer)
    # byte-identical to the pre-adapter jtag-detect / program-volatile argv
    detect = jtag_detect_step(config)
    assert detect is not None  # openFPGALoader has a detect step; a programmer without one returns None
    assert detect.argv == ("openFPGALoader", "-c", "digilent_hs2", "--detect")
    assert program_volatile_step(config).argv == (
        "openFPGALoader",
        "-c",
        "digilent_hs2",
        "/repo/projects/vivado-shell/project.runs/impl_1/Top_wrapper.bit",
    )


def test_a_flash_board_declares_the_vivado_programmer() -> None:
    from dau_build.tests.platform_fixtures import probe_platform

    flash_board = probe_platform().model_copy(update={"programmer": VivadoHwServerProgrammer()})
    config = HardwareToolchainConfig.for_platform(flash_board, work_root=Path("/w"), vivado_executable="vivado")
    programmer = config.resolve_programmer()
    assert isinstance(programmer, VivadoHwServerProgrammer)
    step = programmer.program_step(config, mode="persistent")
    assert step.name == "flash"
    assert "vivado -mode batch -source scripts/flash.tcl" in step.argv[2]
    # the hw_server path has no volatile mode: the Programmer default is
    # refused loudly instead of silently writing SPI
    with pytest.raises(ValueError, match="no volatile programming path"):
        programmer.program_step(config)


def test_explicit_programmer_override_beats_the_platform_programmer() -> None:
    from dau_build.programmers import VivadoHwServerProgrammer

    # an explicit programmer wins over a jtag board's default (symmetric to
    # an explicit backend= over the spec-derived default)
    config = _bench_config(work_root=Path("/w"), programmer=VivadoHwServerProgrammer())
    assert isinstance(config.resolve_programmer(), VivadoHwServerProgrammer)


def test_detect_less_programmer_yields_a_plan_without_a_detect_step() -> None:
    # detection is optional (Vivado has no JTAG detect step) — but a flash
    # board refuses the volatile build-and-program plan outright: persistent
    # SPI writes only happen through an explicit flash request
    config = _bench_config(work_root=Path("/w"), vivado_executable="vivado", default_programmer=VivadoHwServerProgrammer())
    assert config.resolve_programmer().detect_step(config) is None
    with pytest.raises(ValueError, match="no volatile programming path"):
        build_and_program_plan(config)


def test_stage_command_records_the_callers_staging_task(tmp_path: Path, monkeypatch) -> None:
    # the caller's staging task lives in its own config tree (a package's
    # hydra.lernaplugins entry point in practice; a --config-dir here)
    from dau_build.config import compose_config

    config_dir = tmp_path / "configs"
    task_dir = config_dir / "task" / "tasks" / "stage"
    task_dir.mkdir(parents=True)
    (task_dir / "acme-stage-vivado-overlay.yaml").write_text("# @package model\ndefaults:\n  - tasks/stage/stage-vivado-overlay\n  - _self_\n")
    monkeypatch.setattr(vivado_backend, "_compose_recorded_command", lambda overrides: compose_config(overrides, config_dir=str(config_dir)).cfg)
    definition = _acme_overlay_definition()
    request = VivadoProjectGenerationRequest(
        platform="vivado-xdma",
        shell="xdma-shell",
        register_map_version="0.3",
        source_shell_root=Path("/repo/projects/nite"),
        work_root=tmp_path,
        dau_core_root=Path("/repo/dau-core"),
        dau_driver_root=Path("/repo/dau-driver"),
        overlay_definition=definition,
        stage_task_name="tasks/stage/acme-stage-vivado-overlay",
    )
    project = vivado_backend.vivado_project_generation_manifest(request)
    manifest = dict(project.items())
    manifest_path = request.backend_request.resolved_manifest_path
    command_plan_path = request.backend_request.resolved_command_plan_path

    # the recorded command replays the caller's (definition-composing) task,
    # so no hydra-missing marker is needed
    assert manifest["stage_task"] == "tasks/stage/acme-stage-vivado-overlay"
    assert "task=tasks/stage/acme-stage-vivado-overlay" in manifest["stage_command"]
    assert "overlay_definition" not in manifest["stage_command"]
    assert (
        vivado_backend._validate_project_manifest_commands(project_manifest=project, manifest_path=manifest_path, command_plan_path=command_plan_path)
        == ()
    )

    # a stage_command rewritten to the packaged default task fails validation
    tampered = project.model_copy(
        update={"stage_command": project.stage_command.replace("task=tasks/stage/acme-stage-vivado-overlay", "task=tasks/stage/stage-vivado-overlay")}
    )
    errors = vivado_backend._validate_project_manifest_commands(
        project_manifest=tampered, manifest_path=manifest_path, command_plan_path=command_plan_path
    )
    assert any("stage_command" in error for error in errors)

    # the default task name records no stage_task key (byte-identity)
    default = dict(
        vivado_backend.vivado_project_generation_manifest(
            VivadoProjectGenerationRequest(
                platform="vivado-xdma",
                shell="xdma-shell",
                register_map_version="0.3",
                source_shell_root=Path("/repo/projects/nite"),
                work_root=tmp_path,
                dau_core_root=Path("/repo/dau-core"),
                dau_driver_root=Path("/repo/dau-driver"),
            )
        ).items()
    )
    assert "stage_task" not in default


def test_host_access_is_explicit_about_bdfs_and_patterns() -> None:
    from pydantic import ValidationError

    from dau_build.platforms import HostAccess
    from dau_build.tests.platform_fixtures import probe_platform

    # rescan_bdfs / runtime_pm_patterns are required: a board must state its
    # own values (empty is meaningful, silence is not)
    with pytest.raises(ValidationError):
        HostAccess(pci_id="10ee:9038", endpoint_bdf="0000:65:00.0")  # ty: ignore[missing-argument]  # the required fields are the point

    # empty tuples are authoritative — never silently one board's defaults
    bare = probe_platform()
    assert bare.host_access is not None
    bare = bare.model_copy(update={"host_access": bare.host_access.model_copy(update={"rescan_bdfs": (), "runtime_pm_patterns": ()})})
    config = HardwareToolchainConfig.for_platform(bare, work_root=Path("/w"))
    steps = recovery_plan(config)
    by_name = {step.name: step for step in steps}
    assert by_name["thunderbolt-hold"].argv == ("dau-utils-pci-runtime-pm", "hold")
    # with no bridge bdfs the rescan is the bare global write (sudo-fronted on this board)
    assert by_name["pci-rescan"].argv[-1] == "echo 1 > /sys/bus/pci/rescan"


def test_stage_task_name_must_be_non_empty(tmp_path: Path) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="stage_task_name"):
        VivadoProjectGenerationRequest(
            platform="vivado-xdma",
            shell="xdma-shell",
            register_map_version="0.3",
            source_shell_root=Path("/repo/projects/nite"),
            work_root=tmp_path,
            dau_core_root=Path("/repo/dau-core"),
            dau_driver_root=Path("/repo/dau-driver"),
            stage_task_name="",
        )


def test_sram_program_plan_is_the_proven_ladder() -> None:
    """The volatile reprogram ladder, pinned step by step: every entry
    exists for a bench-discovered reason and the order is the safety."""
    from dau_build.hardware_plan import SramProgramPlan

    config = _bench_config(
        work_root=Path("/tmp/w"),
        bitstream_path=Path("/tmp/design.bit"),
        reset_bridge_bdf="0000:00:1c.4",
    )
    steps = SramProgramPlan(verify_command="sudo probe-magic").compose(config)
    assert [step.name for step in steps] == [
        "pm-hold-path",
        "deadman-arm",
        "remove-endpoint",
        "program-volatile",
        "secondary-bus-reset",
        "pci-global-rescan-settle",
        "lspci-endpoint",
        "verify-device",
        "deadman-disarm",
    ]
    by_name = {step.name: step.command_line for step in steps}
    hold = by_name["pm-hold-path"]
    assert "dau-utils-pci-runtime-pm hold --device 0000:01:00.0" in hold
    # tolerant ONLY when the endpoint is absent; a hold failure with the
    # device present must fail the step
    assert "if [ -e /sys/bus/pci/devices/0000:01:00.0 ]" in hold
    assert "pm hold skipped (device absent)" in hold
    # the PATH above the endpoint is held too, and BEFORE it: the next step
    # removes the endpoint, and on a hot-plug path nothing else keeps the
    # bridges awake once its sysfs node is gone
    for pattern in ("Xilinx", "10ee:9034"):
        assert f"--pattern {pattern}" in hold, pattern
    assert hold.index("--pattern Xilinx") < hold.index("if [ -e /sys/bus/pci/devices/0000:01:00.0 ]")
    # BY PATTERN, never by an explicit BDF list: naming devices makes the
    # runtime-PM tool exit non-zero for any that is missing, which would
    # abort recovery of a board whose hot-plug tunnel collapsed -- precisely
    # when the USB JTAG programmer could still reach it
    assert "--device 0000:00:1c.4" not in hold
    # the path hold still gates the endpoint hold rather than falling through
    assert "&& {" in hold

    # a platform declaring no patterns holds nothing extra -- the behaviour
    # it had before the path hold existed, not a new failure
    bare = SramProgramPlan().compose(_bench_config(work_root=Path("/tmp/w"), runtime_pm_patterns=()))
    bare_hold = {step.name: step.command_line for step in bare}["pm-hold-path"]
    assert "--pattern" not in bare_hold
    assert "if [ -e /sys/bus/pci/devices/0000:01:00.0 ]" in bare_hold
    assert by_name["deadman-arm"] == "dau-utils-deadman arm --timeout 180"
    assert by_name["program-volatile"] == "openFPGALoader -c digilent_hs2 /tmp/design.bit"
    assert "-f" not in by_name["program-volatile"].split()  # VOLATILE, never raw persistent
    assert "setpci -s 0000:00:1c.4 BRIDGE_CONTROL=40:40 && sleep 0.6" in by_name["secondary-bus-reset"]
    assert "BRIDGE_CONTROL=00:40 && sleep 1.5" in by_name["secondary-bus-reset"]  # && so a setpci failure fails the step
    assert "echo 1 > /sys/bus/pci/rescan && sleep 4" in by_name["pci-global-rescan-settle"]
    assert by_name["verify-device"].endswith("'sudo probe-magic'")
    assert by_name["deadman-disarm"] == "dau-utils-deadman disarm"

    # without the injected verify the step is absent, ladder otherwise identical
    bare = SramProgramPlan().compose(config)
    assert [step.name for step in bare] == [step.name for step in steps if step.name != "verify-device"]


def test_sram_program_plan_removes_the_bridge_where_the_host_needs_it() -> None:
    """A rescan does not reprogram an enabled bridge's windows. On a host
    that declares ``rescan_removes_bridge`` the bridge is removed after the
    bus reset, so the rescan finds it again and opens the windows the new
    design's BARs need."""
    from dau_build.hardware_plan import SramProgramPlan

    config = _bench_config(
        work_root=Path("/tmp/w"),
        bitstream_path=Path("/tmp/design.bit"),
        reset_bridge_bdf="0000:00:1c.4",
        rescan_removes_bridge=True,
        privilege_prefix=("sudo",),
    )
    steps = SramProgramPlan().compose(config)
    names = [step.name for step in steps]
    assert names[names.index("secondary-bus-reset") : names.index("lspci-endpoint")] == [
        "secondary-bus-reset",
        "remove-bridge",
        "pci-global-rescan-settle",
    ]
    remove = next(step for step in steps if step.name == "remove-bridge")
    assert remove.argv[:3] == ("sudo", "sh", "-c")
    assert remove.command_line.endswith("'echo 1 > /sys/bus/pci/devices/0000:00:1c.4/remove'")


def test_sram_program_plan_prefixes_only_the_privileged_steps() -> None:
    """The privilege prefix (sudo) fronts the sysfs/setpci/PM-hold steps so
    their writes run as root, but NOT the deadman (it self-escalates via
    `sudo systemctl`) or the JTAG program (it runs as the user) — escalating
    those would change the deadman's unit ownership and need root JTAG."""
    from dau_build.hardware_plan import SramProgramPlan

    config = _bench_config(work_root=Path("/tmp/w"), bitstream_path=Path("/tmp/design.bit"), privilege_prefix=("sudo",))
    by_name = {step.name: step for step in SramProgramPlan().compose(config)}

    for privileged in ("pm-hold-path", "remove-endpoint", "secondary-bus-reset", "pci-global-rescan-settle"):
        assert by_name[privileged].argv[:3] == ("sudo", "sh", "-c"), privileged
    # the redirect runs under sudo (sudo fronts the whole sh -c)
    assert "echo 1 > /sys/bus/pci/rescan" in by_name["pci-global-rescan-settle"].command_line

    for unprivileged in ("deadman-arm", "program-volatile", "lspci-endpoint", "deadman-disarm"):
        assert by_name[unprivileged].argv[0] != "sudo", unprivileged


def test_sram_program_plan_requires_the_bridge_fact() -> None:
    from dau_build.hardware_plan import SramProgramPlan

    # a host without the measured bridge fact must fail with guidance
    config = _bench_config(work_root=Path("/tmp/w"), bitstream_path=Path("/tmp/design.bit"), reset_bridge_bdf=None)
    with pytest.raises(ValueError, match="reset_bridge_bdf"):
        SramProgramPlan().compose(config)


def test_deadman_stays_armed_when_a_step_fails(tmp_path: Path) -> None:
    """The executor's failure semantics ARE the deadman contract: it stops
    at the first failing step and runs only *release cleanup steps after,
    so deadman-disarm (deliberately not named *release) never runs and the
    box self-recovers by forced reboot."""
    from dau_build.hardware_plan import ToolStep, execute_plan_steps

    disarm_marker = tmp_path / "disarmed"
    release_marker = tmp_path / "released"
    steps = (
        ToolStep("deadman-arm", ("true",)),
        ToolStep("program-volatile", ("false",)),  # the wedge
        ToolStep("thunderbolt-release", ("sh", "-c", f"touch {release_marker}")),
        ToolStep("deadman-disarm", ("sh", "-c", f"touch {disarm_marker}")),
    )
    code = execute_plan_steps(steps)
    assert code != 0
    assert release_marker.exists()  # *release cleanup DOES run
    assert not disarm_marker.exists()  # the deadman stays armed


def test_sram_program_plan_composes_from_the_config_group(tmp_path: Path) -> None:
    result = run_request_config(
        "task",
        "tasks/hardware/hardware-plan",
        overrides=[
            "plan=plans/sram-program",
            "platform=platforms/example/probe",
            "platform.placeholders=[]",
            "platform.host_access.runtime_pm_patterns=[]",
            "platform.host_access.rescan_bdfs=['0000:00:1c.4']",
            *model_overrides({"work_root": str(tmp_path), "manifest": str(_built_manifest(tmp_path)[0])}),
        ],
    )
    assert "deadman-arm" in result.message and "secondary-bus-reset" not in result.message.split("deadman-arm")[0]


def test_hardware_plan_task_deadman_executable_is_cli_overridable(tmp_path: Path) -> None:
    result = run_request_config(
        "task",
        "tasks/hardware/hardware-plan",
        overrides=[
            "plan=plans/sram-program",
            "platform=platforms/example/probe",
            "platform.host_access.deadman_executable=/opt/dau/bin/deadman",
            *model_overrides({"work_root": str(tmp_path), "manifest": str(_built_manifest(tmp_path)[0])}),
        ],
    )
    assert "deadman-arm\t/opt/dau/bin/deadman arm --timeout 180" in result.message
    assert "deadman-disarm\t/opt/dau/bin/deadman disarm" in result.message


def test_execute_refuses_missing_deadman_before_any_step(monkeypatch, tmp_path: Path) -> None:
    missing = "/missing/dau-utils-deadman"
    config = _bench_config(
        work_root=tmp_path,
        bitstream_path=Path("/tmp/design.bit"),
        deadman_executable=missing,
    )
    steps = hardware_plan.SramProgramPlan().compose(config)

    monkeypatch.setattr("shutil.which", lambda executable: None if executable == missing else f"/resolved/{executable}")

    def fail_run(*args, **kwargs):
        pytest.fail("no plan step may run before executable preflight succeeds")

    monkeypatch.setattr(hardware_plan.subprocess, "run", fail_run)
    with pytest.raises(RuntimeError) as exc_info:
        hardware_plan.execute_plan_steps(steps)

    message = str(exc_info.value)
    assert missing in message
    assert "deadman-arm" in message
    assert "platform.host_access.deadman_executable" in message


def test_execute_refuses_bare_runtime_pm_executable_under_sudo(monkeypatch, tmp_path: Path) -> None:
    executable = "dau-utils-pci-runtime-pm"
    config = _bench_config(
        work_root=tmp_path,
        bitstream_path=Path("/tmp/design.bit"),
        runtime_pm_executable=executable,
        privilege_prefix=("sudo",),
    )
    steps = hardware_plan.SramProgramPlan().compose(config)

    # Finding the script in the user's virtualenv does not make it visible
    # under sudo's secure_path.
    monkeypatch.setattr("shutil.which", lambda candidate: f"/home/operator/.venv/bin/{candidate}")
    monkeypatch.setattr(hardware_plan.subprocess, "run", lambda *args, **kwargs: pytest.fail("no plan step may run"))

    with pytest.raises(RuntimeError) as exc_info:
        hardware_plan.execute_plan_steps(steps)

    message = str(exc_info.value)
    assert executable in message
    assert "pm-hold-path" in message
    assert "platform.host_access.runtime_pm_executable" in message


def test_hardware_plan_task_privilege_prefix_is_cli_overridable(tmp_path: Path) -> None:
    """The privilege prefix is a host_access fact, overridden on the composed
    platform (e.g. clear it to run as root)."""
    result = run_request_config(
        "task",
        "tasks/hardware/hardware-plan",
        overrides=[
            "plan=plans/sram-program",
            "platform=platforms/example/probe",
            "platform.host_access.privilege_prefix=[]",
            *model_overrides({"work_root": str(tmp_path), "manifest": str(_built_manifest(tmp_path)[0])}),
        ],
    )
    # the board defaults to sudo; the override clears it (already-root invocation)
    assert "remove-endpoint\tsh -c" in result.message and "remove-endpoint\tsudo" not in result.message


def test_spi_boot_board_flash_plan_takes_the_cfgmem_path() -> None:
    """A raw-bit -f write to an SPIx4-boot flash leaves the board
    memory-dead: the flash plan must route persistent writes through the
    vivado cfgmem path and end with the cold-power-cycle notice."""
    config = _bench_config(work_root=Path("/w"), spi_boot_buswidth=4)
    steps = flash_plan(config)
    names = [step.name for step in steps]
    assert names == ["thunderbolt-hold", "flash", "thunderbolt-release", "cold-power-cycle-required"]
    flash = next(step for step in steps if step.name == "flash")
    assert "flash.tcl" in flash.command_line
    assert " -f " not in f" {flash.command_line} "
    notice = next(step for step in steps if step.name == "cold-power-cycle-required")
    assert "cold power cycle" in notice.command_line


def test_openfpgaloader_refuses_persistent_on_spi_boot() -> None:
    from dau_build.programmers import OpenFpgaLoaderProgrammer

    config = _bench_config(work_root=Path("/w"), spi_boot_buswidth=4)
    with pytest.raises(ValueError, match="memory-dead"):
        OpenFpgaLoaderProgrammer().program_step(config, mode="persistent")
    # volatile stays available (the SRAM ladder), and a non-SPI-boot board
    # keeps the raw persistent path
    volatile = OpenFpgaLoaderProgrammer().program_step(config, mode="volatile")
    assert "-f" not in volatile.argv
    plain = _bench_config(work_root=Path("/w"))
    persistent = OpenFpgaLoaderProgrammer().program_step(plain, mode="persistent")
    assert "-f" in persistent.argv


def test_platform_carries_the_spi_boot_fact() -> None:
    from dau_build.tests.platform_fixtures import probe_platform

    platform = probe_platform()
    assert platform.spi_boot_buswidth == 4
    config = HardwareToolchainConfig.for_platform(platform, work_root=Path("/w"))
    assert config.spi_boot_buswidth == 4


def test_cfgmem_route_refuses_an_external_bitstream() -> None:
    """flash.tcl programs the work tree's own generated image: an explicit
    bitstream override must fail loudly, never flash a stale artifact."""
    config = _bench_config(work_root=Path("/w"), spi_boot_buswidth=4, bitstream_path=Path("/elsewhere/design.bit"))
    with pytest.raises(ValueError, match="cannot take an external"):
        flash_plan(config)


def test_explicit_cfgmem_programmer_also_refuses_external_bitstreams() -> None:
    from dau_build.programmers import VivadoHwServerProgrammer

    config = _bench_config(
        work_root=Path("/w"),
        spi_boot_buswidth=4,
        bitstream_path=Path("/elsewhere/design.bit"),
        programmer=VivadoHwServerProgrammer(),
    )
    with pytest.raises(ValueError, match="cannot take an external"):
        flash_plan(config)


def test_toolchain_config_rejects_an_unsupported_spi_width() -> None:
    import pydantic

    with pytest.raises(pydantic.ValidationError):
        HardwareToolchainConfig(work_root=Path("/w"), spi_boot_buswidth=2)  # ty: ignore[invalid-argument-type]  # deliberately invalid: the test is that it is refused


def test_device_lock_path_is_user_private_and_tmpdir_independent(monkeypatch) -> None:
    from dau_build.hardware_plan import device_lock_path

    # the per-user runtime dir, never world-writable /tmp; TMPDIR must not move it
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
    monkeypatch.setenv("TMPDIR", "/some/other/tmp")
    a = device_lock_path("0000:01:00.0")
    monkeypatch.setenv("TMPDIR", "/yet/another")
    b = device_lock_path("0000:01:00.0")
    assert a == b == Path("/run/user/1000/dau/dau-hw-0000-01-00-0.lock")
    assert "/tmp/" not in str(a)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    assert device_lock_path("0000:01:00.0") == Path.home() / ".dau" / "locks" / "dau-hw-0000-01-00-0.lock"


def test_device_lock_path_canonicalizes_bdf_case() -> None:
    from dau_build.hardware_plan import device_lock_path

    # equivalent spellings must key ONE lock, else serialization is defeated
    assert device_lock_path("0000:0A:00.0") == device_lock_path("0000:0a:00.0")


def test_execute_serializes_on_the_device_lock(tmp_path, monkeypatch) -> None:
    """Two overlapping executions of a device plan must not interleave: the
    second blocks on the endpoint lock until the first releases."""
    import threading
    import time

    from dau_build.hardware_plan import ToolStep, execute_plan_steps

    # pin the lock path to this test's tmp dir (the monkeypatch targets the
    # module attribute the executor reads, so no direct import is needed)
    monkeypatch.setattr("dau_build.hardware_plan.device_lock_path", lambda bdf: tmp_path / "dev.lock")
    log = tmp_path / "order.log"
    # each "run" appends enter/exit around a sleep; if they interleave the
    # log shows enter,enter — serialized it shows enter,exit,enter,exit
    step = ToolStep("work", ("sh", "-c", f"echo enter >> {log}; sleep 0.4; echo exit >> {log}"))

    def run():
        execute_plan_steps((step,), endpoint_bdf="0000:01:00.0")

    threads = [threading.Thread(target=run) for _ in range(2)]
    threads[0].start()
    time.sleep(0.05)
    threads[1].start()
    for thread in threads:
        thread.join()
    assert log.read_text().split() == ["enter", "exit", "enter", "exit"]


def test_execute_without_a_device_runs_unserialized(tmp_path) -> None:
    from dau_build.hardware_plan import ToolStep, execute_plan_steps

    marker = tmp_path / "ran"
    code = execute_plan_steps((ToolStep("t", ("sh", "-c", f"touch {marker}")),))
    assert code == 0 and marker.exists()


def test_shell_staging_refuses_an_rsync_that_would_delete_the_wrong_tree(tmp_path: Path) -> None:
    from dau_build.hardware_plan import _stage_shell_script

    source = tmp_path / "shell"
    source.mkdir()
    assert "rsync -a --delete" in _stage_shell_script(source_shell_root=source, work_root=tmp_path / "work")
    with pytest.raises(ValueError, match="same directory"):
        _stage_shell_script(source_shell_root=source, work_root=source)
    with pytest.raises(ValueError, match="nested roots"):
        _stage_shell_script(source_shell_root=source, work_root=source / "inner")
    with pytest.raises(ValueError, match="filesystem root or home"):
        _stage_shell_script(source_shell_root=source, work_root=Path.home())
    with pytest.raises(ValueError, match="empty or '.' path"):
        _stage_shell_script(source_shell_root=source, work_root=Path(""))


def _built_manifest_with_cfgmem(tmp_path: Path) -> tuple[Path, Path]:
    """A built manifest of an SPI-boot board's shell (bitstream plus the cfgmem
    image); returns (manifest_path, the cfgmem snapshot the spi-flash plan writes)."""
    from dau_build.packaging import load_artifact_manifest
    from dau_build.shell_build import flash_snapshot_path, write_shell_build_manifest

    output_root = tmp_path / "built"
    output_root.mkdir(parents=True, exist_ok=True)
    (output_root / "dau_mm_job.bit").write_bytes(b"\x00\x01bitstream")
    (output_root / "dau_mm_job.mcs").write_text(":020000040000FA\n")
    manifest_path = write_shell_build_manifest(output_root, name="test-shell", metadata={"build_status": "built", "wns_ns": 0.1})
    digest = next(a for a in load_artifact_manifest(manifest_path).artifacts if a.role == "cfgmem").digest
    assert digest is not None
    return manifest_path, flash_snapshot_path(tmp_path / "work", digest, role="cfgmem")


def test_spi_flash_writes_the_cfgmem_image_then_power_cycles(tmp_path: Path) -> None:
    manifest_path, snapshot = _built_manifest_with_cfgmem(tmp_path)
    result = _run_plan(
        "spi-flash",
        plan_fields=(
            "+platform.host_access.spi_bridge_bitstream=/usr/local/share/openFPGALoader/spiOverJtag_xc7k325tffg676.bit.gz",
            "plan.wake_after_s=90",
        ),
        work_root=str(tmp_path / "work"),
        manifest=str(manifest_path),
    )
    lines = result.message.splitlines()
    assert [line.split("\t")[0] for line in lines] == ["deadman-arm", "remove-endpoint", "program-cfgmem", "cold-power-cycle"]
    assert lines[0] == "deadman-arm\tdau-utils-deadman arm --timeout 1200"
    # the part without its speed grade, the host's bridge, the cfgmem snapshot
    assert snapshot.suffix == ".mcs"
    assert lines[2] == (
        "program-cfgmem\topenFPGALoader -c digilent_hs2 --fpga-part xc7k325tffg676 "
        f"-B /usr/local/share/openFPGALoader/spiOverJtag_xc7k325tffg676.bit.gz -f {snapshot}"
    )
    assert lines[3].endswith("sh -c 'rtcwake -m no -s 90 && systemctl poweroff'")
    # the power cycle ends the deadman; nothing disarms it first
    assert "disarm" not in result.message


def test_spi_flash_needs_a_cfgmem_image_and_a_bridge(tmp_path: Path) -> None:
    # a build without the cfgmem image (a board that does not boot from flash)
    manifest_path, _ = _built_manifest(tmp_path)
    with pytest.raises(BuildStepError, match="exactly one cfgmem artifact"):
        _run_plan("spi-flash", work_root=str(tmp_path / "work"), manifest=str(manifest_path))
    cfgmem_manifest, _ = _built_manifest_with_cfgmem(tmp_path / "spi")
    with pytest.raises(Exception, match="spi_bridge_bitstream is unset"):
        _run_plan("spi-flash", work_root=str(tmp_path / "work"), manifest=str(cfgmem_manifest))


def test_spi_flash_refuses_a_board_that_does_not_boot_from_flash(tmp_path: Path) -> None:
    manifest_path, _ = _built_manifest_with_cfgmem(tmp_path)
    with pytest.raises(Exception, match="declares no spi_boot_buswidth"):
        _run_plan(
            "spi-flash",
            plan_fields=("platform.spi_boot_buswidth=null", "+platform.host_access.spi_bridge_bitstream=/b.bit.gz"),
            work_root=str(tmp_path / "work"),
            manifest=str(manifest_path),
        )


def test_a_resolved_plan_declares_its_image_and_whether_it_powers_the_host_off() -> None:
    from dau_build.config import resolve_plan

    spi = resolve_plan("plans/spi-flash")
    assert (spi.programs_bitstream, spi.image_role, spi.power_cycles_host) == (True, "cfgmem", True)
    sram = resolve_plan("plans/sram-program")
    assert (sram.programs_bitstream, sram.image_role, sram.power_cycles_host) == (True, "bitstream", False)
    assert not resolve_plan("plans/recovery").programs_bitstream


@pytest.mark.parametrize("task", ["tasks/stage/stage-vivado-overlay", "tasks/stage/stage-vivado-project"])
def test_staged_manifests_record_the_register_map_the_identity_registers_implement(task: str, tmp_path: Path) -> None:
    """The register-map version is stated once, by the task config, and
    reaches the manifest unchanged. The grafted identity registers implement
    0.3 (job capacity words); the manifests used to record 0.1."""
    from hydra.utils import instantiate
    from pydantic import ValidationError

    from dau_build.build_steps import VivadoOverlayStageTask
    from dau_build.config import request_config

    fields = {"work_root": tmp_path / "work", "dau_core_root": "/repo/dau-core"}
    if task.endswith("project"):
        fields |= {"source_shell_root": tmp_path / "seed", "dau_driver_root": "/repo/dau-driver"}
    staged = instantiate(request_config("task", task, overrides=model_overrides(fields)).cfg.model, _convert_="all")
    payload = _decoded_write_step_payload(next(step for step in staged.stage_steps() if step.name == "write-dau-manifest"))
    assert "register_map_version=0.3" in payload.splitlines()

    for model in (VivadoBackendRequest, VivadoProjectGenerationRequest, VivadoOverlayStageTask):
        assert model.model_fields["register_map_version"].is_required()
    with pytest.raises(ValidationError, match="register_map_version"):
        VivadoBackendRequest.model_validate({"dau_core_hdl_root": "/repo/hdl", "build_root": tmp_path})


def test_backend_manifest_reads_through_its_model(tmp_path: Path) -> None:
    """The backend manifest is one model on both sides: the staged text
    reads back to the same model, the Tcl-appended lines (overlay runtime
    entries, the build outcome) override the planned ones, and a key that is
    neither a field nor a declared overlay key is refused."""
    from dau_build.key_value_manifest import KeyValueManifestError
    from dau_build.vivado_backend import VivadoBackendManifest

    request = VivadoBackendRequest(
        platform="vivado-xdma",
        shell="xdma-shell",
        dau_core_hdl_root=Path("/repo/acme/hdl"),
        build_root=tmp_path,
        register_map_version="0.3",
        overlay_definition=_acme_overlay_definition(),
    )
    staged = vivado_backend.vivado_backend_manifest(request)
    assert VivadoBackendManifest.from_text(staged.to_text()) == staged
    assert set(staged.overlay_keys) >= set(staged.overlay_items)

    runtime = "".join(f"{key}={value}\n" for key, value in _acme_overlay_definition().runtime_manifest_entries)
    built = VivadoBackendManifest.from_text(staged.to_text() + runtime + "wns_ns=0.125\nbuild_status=built\n")
    assert (built.build_status, built.wns_ns) == ("built", 0.125)

    with pytest.raises(KeyValueManifestError, match="unknown manifest key"):
        VivadoBackendManifest.from_text(staged.to_text() + "bitstreem=project.runs/impl_1/Top_wrapper.bit\n")
    with pytest.raises(KeyValueManifestError, match="wns_ns"):
        VivadoBackendManifest.from_text(staged.to_text() + "wns_ns=-0.2\nbuild_status=built\n")


def test_project_manifest_refuses_an_unknown_key(tmp_path: Path) -> None:
    from dau_build.key_value_manifest import KeyValueManifestError
    from dau_build.vivado_backend import VivadoProjectManifest

    request = VivadoProjectGenerationRequest(
        platform="vivado-xdma",
        shell="xdma-shell",
        register_map_version="0.3",
        source_shell_root=Path("/repo/projects/nite"),
        work_root=tmp_path,
        dau_core_root=Path("/repo/dau-core"),
        dau_driver_root=Path("/repo/dau-driver"),
    )
    text = vivado_backend.vivado_project_generation_manifest_text(request)
    assert VivadoProjectManifest.from_text(text).work_root == tmp_path.as_posix()
    with pytest.raises(KeyValueManifestError, match="xdma_modul"):
        VivadoProjectManifest.from_text(text.replace("xdma_module=", "xdma_modul="))


def test_platform_and_shell_labels_come_from_config() -> None:
    """The manifest's platform and shell labels are set by the task config or
    the caller; no model supplies one board's names as a default."""
    from dau_build.build_steps import VivadoOverlayStageTask

    for model, fields in (
        (VivadoBackendRequest, ("platform", "shell")),
        (VivadoProjectGenerationRequest, ("platform", "shell")),
        (VivadoOverlayStageTask, ("backend_platform", "backend_shell")),
    ):
        assert all(model.model_fields[field].is_required() for field in fields), model.__name__
