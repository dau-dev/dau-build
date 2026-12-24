from __future__ import annotations

import base64
import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Literal, overload

from ccflow import BaseModel
from pydantic import ConfigDict

from dau_build.programmers import Programmer, VivadoHwServerProgrammer
from dau_build.vivado_backend import (
    VALIDATE_TASK_NAME,
    VivadoBackendArtifactValidation,
    VivadoBackendRequest,
    VivadoOverlayDefinition,
    VivadoProjectArtifactValidation,
    VivadoProjectGenerationRequest,
    dau_overlay_tcl,
    generate_vivado_backend_artifacts,
    generate_vivado_project_generation_artifacts,
    overlay_build_script as vivado_overlay_build_script,
    source_only_vivado_driver_path,
    source_only_vivado_driver_tcl,
    validate_vivado_backend_artifact_bundle,
    validate_vivado_project_artifact_bundle,
    vivado_build_tcl,
)

if TYPE_CHECKING:
    from dau_build.platforms import PlatformDefinition

SHELL_STAGE_EXCLUDES = (
    ".Xil",
    "project.cache",
    "project.gen",
    "project.hw",
    "project.runs",
    "*.jou",
    "*.log",
    "hs_err_pid*.log",
)


class ToolStep(BaseModel):
    name: str
    argv: tuple[str, ...]
    required_executable: str | None = None
    executable_override: str | None = None
    executable_requires_absolute: bool = False

    def __init__(
        self,
        name: str,
        argv: tuple[str, ...] = (),
        *,
        required_executable: str | None = None,
        executable_override: str | None = None,
        executable_requires_absolute: bool = False,
    ) -> None:
        super().__init__(
            name=name,
            argv=argv,
            required_executable=required_executable,
            executable_override=executable_override,
            executable_requires_absolute=executable_requires_absolute,
        )

    @property
    def command_line(self) -> str:
        return shlex.join(self.argv)


class HardwareToolchainConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    work_root: Path
    bitstream_path: Path | None = None
    vivado_executable: str = "vivado"
    vivado_invocation: Literal["standard", "source-only"] = "standard"
    vivado_mount_root: Path | None = None
    openfpgaloader_executable: str = "openFPGALoader"
    # host access is board/host configuration, never code defaults: compose
    # it from a platform's host_access (for_platform). Steps that need an
    # unset (None) fact fail with guidance; an explicit empty tuple is
    # meaningful (global rescan only / no runtime-PM holds) and renders as
    # such.
    runtime_pm_executable: str | None = None
    deadman_executable: str | None = None
    runtime_pm_patterns: tuple[str, ...] | None = None
    jtag_cable: str | None = None
    endpoint_bdf: str | None = None
    reset_bridge_bdf: str | None = None
    rescan_removes_bridge: bool = False
    expected_endpoint_id: str | None = None
    rescan_bdfs: tuple[str, ...] | None = None
    # the board's default programmer (PlatformDefinition.programmer); an
    # explicit `programmer` (composed from the `programmer` group) wins
    default_programmer: Programmer | None = None
    # only 4 is supported: the cfgmem generator writes SPIx4 (see
    # PlatformDefinition.spi_boot_buswidth)
    spi_boot_buswidth: Literal[4] | None = None
    # command prefix for the privileged PCIe steps (sysfs/setpci/PM hold);
    # the deadman self-escalates and the JTAG programmer runs as the user, so
    # only the sysfs-writing steps carry it. Empty = already privileged.
    privilege_prefix: tuple[str, ...] = ()
    # the board's part (PlatformDefinition.part) and this host's SPI-over-JTAG
    # bridge for it (HostAccess.spi_bridge_bitstream): the spi-flash plan needs
    # both to reach the configuration flash
    fpga_part: str | None = None
    spi_bridge_bitstream: str | None = None
    programmer: Programmer | None = None

    @classmethod
    def for_platform(
        cls, platform: PlatformDefinition | None, *, work_root: Path, programmer: Programmer | None = None, **toolchain: Any
    ) -> HardwareToolchainConfig:
        """Compose the toolchain config from a registered platform: its
        ``host_access`` (board/host config, not code defaults), part, SPI
        boot width and default programmer. ``toolchain`` sets the tool
        fields (Vivado, openFPGALoader, bitstream); host access is changed
        through the platform (``platform.host_access.<field>=...``), never
        here. ``platform`` may be ``None`` (a platform-less compose), in
        which case every board fact stays unset and steps that need one
        fail with guidance."""
        values: dict[str, Any] = {}
        access = platform.host_access if platform is not None else None
        if access is not None:
            values = {
                "expected_endpoint_id": access.pci_id,
                "endpoint_bdf": access.endpoint_bdf,
                "jtag_cable": access.jtag_cable,
                "runtime_pm_executable": access.runtime_pm_executable,
                "deadman_executable": access.deadman_executable,
                # authoritative including empty (global rescan only / no
                # runtime-PM holds)
                "rescan_bdfs": access.rescan_bdfs,
                "runtime_pm_patterns": access.runtime_pm_patterns,
                "reset_bridge_bdf": access.reset_bridge_bdf,
                "rescan_removes_bridge": access.rescan_removes_bridge,
                "privilege_prefix": access.privilege_prefix,
                "spi_bridge_bitstream": access.spi_bridge_bitstream,
            }
        if platform is not None:
            values["default_programmer"] = platform.programmer
            values["spi_boot_buswidth"] = platform.spi_boot_buswidth
            values["fpga_part"] = platform.part
        return cls(work_root=work_root, programmer=programmer, **values, **toolchain)

    def resolve_programmer(self, *, vivado_settings: Path | None = None) -> Programmer:
        """The composed ``Programmer``: an explicit ``programmer`` override,
        else the platform's default programmer. ``vivado_settings`` (the
        flash plan's settings path) fills in a Vivado programmer that names
        none of its own."""
        programmer = self.programmer if self.programmer is not None else self.default_programmer
        if programmer is None:
            raise ValueError("no programmer is composed: select programmer=programmers/<name>, or a platform that declares its programmer")
        if isinstance(programmer, VivadoHwServerProgrammer) and programmer.vivado_settings is None and vivado_settings is not None:
            return programmer.model_copy(update={"vivado_settings": vivado_settings})
        return programmer

    @property
    def project_tcl(self) -> Path:
        return self.work_root / "project.tcl"

    @property
    def bitstream(self) -> Path:
        if self.bitstream_path is not None:
            if self.bitstream_path.is_absolute():
                return self.bitstream_path
            return self.work_root / self.bitstream_path
        return self.work_root / "project.runs" / "impl_1" / "Top_wrapper.bit"

    @property
    def lspci_slot(self) -> str:
        return self.required_host_access("endpoint_bdf").removeprefix("0000:")

    @overload
    def required_host_access(self, field_name: Literal["rescan_bdfs", "runtime_pm_patterns"]) -> tuple[str, ...]: ...

    @overload
    def required_host_access(
        self,
        field_name: Literal[
            "endpoint_bdf",
            "expected_endpoint_id",
            "jtag_cable",
            "reset_bridge_bdf",
            "runtime_pm_executable",
            "deadman_executable",
            "fpga_part",
            "spi_bridge_bitstream",
        ],
    ) -> str: ...

    def required_host_access(self, field_name: str) -> str | tuple[str, ...]:
        """A host-access fact a plan step needs; unset means the caller
        composed no host configuration (dau-build carries none, and a board
        option alone has none)."""
        value = getattr(self, field_name)
        if value is None:
            raise ValueError(
                f"{field_name} is unset: hardware access is host configuration — "
                f"compose platform=platforms/<vendor>/<board>-<host> with host_access (or set {_PLATFORM_FIELD[field_name]}=...)"
            )
        return value


# where each host-access fact of the toolchain config is set on the composed platform
_PLATFORM_FIELD = {
    "expected_endpoint_id": "platform.host_access.pci_id",
    "fpga_part": "platform.part",
    **{
        name: f"platform.host_access.{name}"
        for name in (
            "endpoint_bdf",
            "jtag_cable",
            "reset_bridge_bdf",
            "runtime_pm_executable",
            "deadman_executable",
            "runtime_pm_patterns",
            "rescan_bdfs",
            "spi_bridge_bitstream",
        )
    },
}


# resolve forward-ref annotations (this module uses `from __future__ import
# annotations`, so pydantic needs the models rebuilt against module globals)
ToolStep.model_rebuild()
HardwareToolchainConfig.model_rebuild()


def build_and_program_plan(config: HardwareToolchainConfig) -> tuple[ToolStep, ...]:
    return (
        thunderbolt_hold_step(config),
        vivado_build_step(config),
        *detect_steps(config),
        program_volatile_step(config),
        pci_rescan_step(config),
        lspci_endpoint_step(config),
    )


def recovery_plan(config: HardwareToolchainConfig) -> tuple[ToolStep, ...]:
    return (
        thunderbolt_hold_step(config),
        remove_endpoint_step(config),
        program_volatile_step(config),
        pci_rescan_step(config),
        lspci_endpoint_step(config),
    )


def local_build_and_program_plan(
    config: HardwareToolchainConfig,
    *,
    dau_core_root: Path,
    source_shell_root: Path | None = None,
    overlay_tcl: Path = Path("scripts/dau_overlay.tcl"),
    dau_utils_root: Path | None = None,
    smoke_command: str | None = None,
    python: str = "python3",
    vivado_settings: Path | None = None,
    overlay_definition: VivadoOverlayDefinition | None = None,
) -> tuple[ToolStep, ...]:
    overlay_path = _work_path(config.work_root, overlay_tcl)
    build_tcl = Path("scripts/dau_build.tcl")
    build_tcl_path = _work_path(config.work_root, build_tcl)
    vivado_path_base = config.work_root.resolve(strict=False) if config.vivado_mount_root is not None else None
    overlay_source = dau_overlay_tcl(dau_core_root / "dau_core" / "hdl", vivado_path_base=vivado_path_base, overlay_definition=overlay_definition)
    build_tcl_source = vivado_build_tcl(lane_placements=None if overlay_definition is None else overlay_definition.lane_placements)
    stage_steps = () if source_shell_root is None else stage_shell_plan(config, source_shell_root=source_shell_root)
    return (
        *stage_steps,
        thunderbolt_hold_step(config, dau_utils_root=dau_utils_root, python=python),
        write_dau_overlay_step(overlay_path=overlay_path, source=overlay_source),
        write_vivado_build_script_step(build_tcl_path=build_tcl_path, source=build_tcl_source),
        *_local_vivado_driver_steps(config, overlay_tcl=overlay_tcl, build_tcl=build_tcl),
        vivado_overlay_build_step(config, overlay_tcl=overlay_tcl, build_tcl=build_tcl, vivado_settings=vivado_settings),
        *detect_steps(config),
        remove_endpoint_step(config),
        program_volatile_step(config),
        pci_rescan_step(config),
        lspci_endpoint_step(config),
        *_smoke_steps(smoke_command),
        thunderbolt_release_step(config, dau_utils_root=dau_utils_root, python=python),
    )


def stage_vivado_overlay_plan(
    config: HardwareToolchainConfig,
    *,
    dau_core_root: Path,
    source_shell_root: Path | None = None,
    dau_artifact_bundle: Path | None = None,
    artifact_stem: str = "dau-vivado",
    platform: str,
    shell: str,
    operator_set: tuple[str, ...] = ("identity",),
    register_map_version: str,
    stream_protocol_version: str = "0.1",
    overlay_tcl: Path = Path("scripts/dau_overlay.tcl"),
    manifest_path: Path | None = None,
    command_plan_path: Path | None = None,
    resource_summary_path: Path = Path("reports/dau_utilization.rpt"),
    timing_summary_path: Path = Path("reports/dau_timing_summary.rpt"),
    vivado_log_path: Path = Path("vivado.log"),
    vivado_settings: Path | None = None,
    overlay_definition: VivadoOverlayDefinition | None = None,
) -> tuple[ToolStep, ...]:
    artifacts = generate_vivado_backend_artifacts(
        VivadoBackendRequest(
            dau_core_hdl_root=dau_core_root / "dau_core" / "hdl",
            build_root=config.work_root,
            dau_artifact_bundle_path=dau_artifact_bundle,
            artifact_stem=artifact_stem,
            platform=platform,
            shell=shell,
            operator_set=operator_set,
            register_map_version=register_map_version,
            stream_protocol_version=stream_protocol_version,
            overlay_tcl=overlay_tcl,
            manifest_path=manifest_path,
            command_plan_path=command_plan_path,
            bitstream_path=config.bitstream_path or Path("project.runs/impl_1/Top_wrapper.bit"),
            resource_summary_path=resource_summary_path,
            timing_summary_path=timing_summary_path,
            vivado_log_path=vivado_log_path,
            vivado_settings=vivado_settings,
            vivado_executable=config.vivado_executable,
            vivado_invocation=config.vivado_invocation,
            vivado_mount_root=config.vivado_mount_root,
            overlay_definition=overlay_definition,
        )
    )
    stage_steps = () if source_shell_root is None else stage_shell_plan(config, source_shell_root=source_shell_root)
    return (
        *stage_steps,
        write_dau_overlay_step(overlay_path=artifacts.overlay_tcl_path, source=artifacts.overlay_tcl_text),
        write_dau_manifest_step(manifest_path=artifacts.manifest_path, source=artifacts.manifest_text),
        write_vivado_build_script_step(build_tcl_path=artifacts.build_tcl_path, source=artifacts.build_tcl_text),
        *_backend_vivado_driver_steps(artifacts),
        write_vivado_command_plan_step(command_plan_path=artifacts.command_plan_path, source=artifacts.command_plan_text),
    )


def stage_vivado_project_plan(
    config: HardwareToolchainConfig,
    *,
    source_shell_root: Path,
    dau_core_root: Path,
    dau_driver_root: Path,
    dau_utils_root: Path | None = None,
    dau_artifact_bundle: Path | None = None,
    artifact_stem: str = "dau-vivado",
    platform: str,
    shell: str,
    operator_set: tuple[str, ...] = ("identity",),
    register_map_version: str,
    stream_protocol_version: str = "0.1",
    overlay_tcl: Path = Path("scripts/dau_overlay.tcl"),
    manifest_path: Path | None = None,
    command_plan_path: Path | None = None,
    project_manifest_path: Path | None = None,
    resource_summary_path: Path = Path("reports/dau_utilization.rpt"),
    timing_summary_path: Path = Path("reports/dau_timing_summary.rpt"),
    vivado_log_path: Path = Path("vivado.log"),
    vivado_settings: Path | None = None,
    overlay_definition: VivadoOverlayDefinition | None = None,
    stage_task_name: str | None = None,
) -> tuple[ToolStep, ...]:
    artifacts = generate_vivado_project_generation_artifacts(
        VivadoProjectGenerationRequest(
            source_shell_root=source_shell_root,
            work_root=config.work_root,
            dau_core_root=dau_core_root,
            dau_driver_root=dau_driver_root,
            dau_utils_root=dau_utils_root,
            dau_artifact_bundle_path=dau_artifact_bundle,
            artifact_stem=artifact_stem,
            platform=platform,
            shell=shell,
            operator_set=operator_set,
            register_map_version=register_map_version,
            stream_protocol_version=stream_protocol_version,
            overlay_tcl=overlay_tcl,
            manifest_path=manifest_path,
            command_plan_path=command_plan_path,
            project_manifest_path=project_manifest_path,
            bitstream_path=config.bitstream_path or Path("project.runs/impl_1/Top_wrapper.bit"),
            resource_summary_path=resource_summary_path,
            timing_summary_path=timing_summary_path,
            vivado_log_path=vivado_log_path,
            vivado_settings=vivado_settings,
            vivado_executable=config.vivado_executable,
            vivado_invocation=config.vivado_invocation,
            vivado_mount_root=config.vivado_mount_root,
            overlay_definition=overlay_definition,
            **({} if stage_task_name is None else {"stage_task_name": stage_task_name}),
        )
    )
    backend_artifacts = artifacts.backend_artifacts
    return (
        *stage_shell_plan(config, source_shell_root=source_shell_root),
        write_vivado_project_manifest_step(manifest_path=artifacts.project_manifest_path, source=artifacts.project_manifest_text),
        write_dau_overlay_step(overlay_path=backend_artifacts.overlay_tcl_path, source=backend_artifacts.overlay_tcl_text),
        write_dau_manifest_step(manifest_path=backend_artifacts.manifest_path, source=backend_artifacts.manifest_text),
        write_vivado_build_script_step(build_tcl_path=backend_artifacts.build_tcl_path, source=backend_artifacts.build_tcl_text),
        *_backend_vivado_driver_steps(backend_artifacts),
        write_vivado_command_plan_step(command_plan_path=backend_artifacts.command_plan_path, source=backend_artifacts.command_plan_text),
    )


def stage_shell_plan(
    config: HardwareToolchainConfig,
    *,
    source_shell_root: Path,
) -> tuple[ToolStep, ...]:
    return (stage_shell_step(source_shell_root=source_shell_root, work_root=config.work_root),)


def validate_bitstream_plan(
    config: HardwareToolchainConfig,
    *,
    smoke_command: str | None = None,
    dau_utils_root: Path | None = None,
    python: str = "python3",
) -> tuple[ToolStep, ...]:
    return (
        thunderbolt_hold_step(config, dau_utils_root=dau_utils_root, python=python),
        *detect_steps(config),
        remove_endpoint_step(config),
        program_volatile_step(config),
        pci_rescan_step(config),
        lspci_endpoint_step(config),
        *_smoke_steps(smoke_command),
        thunderbolt_release_step(config, dau_utils_root=dau_utils_root, python=python),
    )


def validate_vivado_artifacts(
    config: HardwareToolchainConfig,
    *,
    manifest_path: Path = Path("dau-vivado.manifest"),
    command_plan_path: Path = Path("dau-vivado.plan"),
    project_manifest_path: Path | None = None,
) -> VivadoBackendArtifactValidation | VivadoProjectArtifactValidation:
    if project_manifest_path is not None:
        return validate_vivado_project_artifact_bundle(
            config.work_root,
            project_manifest_path=project_manifest_path,
            manifest_path=manifest_path,
            command_plan_path=command_plan_path,
        )
    return validate_vivado_backend_artifact_bundle(
        config.work_root,
        manifest_path=manifest_path,
        command_plan_path=command_plan_path,
    )


def flash_plan(
    config: HardwareToolchainConfig,
    *,
    dau_utils_root: Path | None = None,
    python: str = "python3",
    vivado_settings: Path | None = None,
) -> tuple[ToolStep, ...]:
    steps = [
        thunderbolt_hold_step(config, dau_utils_root=dau_utils_root, python=python),
        flash_step(config, vivado_settings=vivado_settings),
        thunderbolt_release_step(config, dau_utils_root=dau_utils_root, python=python),
    ]
    if config.spi_boot_buswidth not in (None, 1):
        # a JTAG/hot reset never runs the SPI configuration sequence: only a
        # physical power-on brings the freshly-flashed image up alive. A
        # printing step, deliberately not executable.
        steps.append(
            ToolStep(
                "cold-power-cycle-required",
                ("sh", "-c", "echo 'NOTE: physical cold power cycle required — the SPI boot sequence only runs from power-on'"),
            )
        )
    return tuple(steps)


def thunderbolt_hold_plan(config: HardwareToolchainConfig) -> tuple[ToolStep, ...]:
    return (thunderbolt_hold_step(config),)


def thunderbolt_release_plan(config: HardwareToolchainConfig) -> tuple[ToolStep, ...]:
    return (thunderbolt_release_step(config),)


def vivado_build_step(config: HardwareToolchainConfig) -> ToolStep:
    return ToolStep(
        "vivado-build",
        (config.vivado_executable, "-mode", "batch", "-source", str(config.project_tcl)),
        required_executable=config.vivado_executable,
        executable_override="model.vivado",
    )


def stage_shell_step(*, source_shell_root: Path, work_root: Path) -> ToolStep:
    return ToolStep("stage-shell", ("sh", "-c", _stage_shell_script(source_shell_root=source_shell_root, work_root=work_root)))


def write_dau_overlay_step(*, overlay_path: Path, source: str) -> ToolStep:
    return _write_text_step("write-dau-overlay", overlay_path, source)


def write_dau_manifest_step(*, manifest_path: Path, source: str) -> ToolStep:
    return _write_text_step("write-dau-manifest", manifest_path, source)


def write_vivado_command_plan_step(*, command_plan_path: Path, source: str) -> ToolStep:
    return _write_text_step("write-vivado-command-plan", command_plan_path, source)


def write_vivado_project_manifest_step(*, manifest_path: Path, source: str) -> ToolStep:
    return _write_text_step("write-vivado-project-manifest", manifest_path, source)


def write_vivado_build_script_step(*, build_tcl_path: Path, source: str) -> ToolStep:
    return _write_text_step("write-vivado-build-script", build_tcl_path, source)


def write_vivado_driver_script_step(*, driver_tcl_path: Path, source: str) -> ToolStep:
    return _write_text_step("write-vivado-driver-script", driver_tcl_path, source)


def _backend_vivado_driver_steps(artifacts) -> tuple[ToolStep, ...]:
    steps: list[ToolStep] = []
    if artifacts.overlay_driver_tcl_path is not None and artifacts.overlay_driver_tcl_text is not None:
        steps.append(write_vivado_driver_script_step(driver_tcl_path=artifacts.overlay_driver_tcl_path, source=artifacts.overlay_driver_tcl_text))
    if artifacts.build_driver_tcl_path is not None and artifacts.build_driver_tcl_text is not None:
        steps.append(write_vivado_driver_script_step(driver_tcl_path=artifacts.build_driver_tcl_path, source=artifacts.build_driver_tcl_text))
    return tuple(steps)


def _local_vivado_driver_steps(config: HardwareToolchainConfig, *, overlay_tcl: Path, build_tcl: Path) -> tuple[ToolStep, ...]:
    if config.vivado_mount_root is None:
        return ()
    overlay_driver_tcl = source_only_vivado_driver_path(overlay_tcl)
    build_driver_tcl = source_only_vivado_driver_path(build_tcl)
    return (
        write_vivado_driver_script_step(
            driver_tcl_path=_work_path(config.work_root, overlay_driver_tcl),
            source=source_only_vivado_driver_tcl(work_root=config.work_root, vivado_mount_root=config.vivado_mount_root, tcl_path=overlay_tcl),
        ),
        write_vivado_driver_script_step(
            driver_tcl_path=_work_path(config.work_root, build_driver_tcl),
            source=source_only_vivado_driver_tcl(work_root=config.work_root, vivado_mount_root=config.vivado_mount_root, tcl_path=build_tcl),
        ),
    )


def _write_text_step(name: str, path: Path, source: str) -> ToolStep:
    payload = base64.b64encode(source.encode("utf-8")).decode("ascii")
    script = f"mkdir -p {shlex.quote(str(path.parent))} && printf %s {shlex.quote(payload)} | base64 -d > {shlex.quote(str(path))}"
    return ToolStep(name, ("sh", "-c", script))


def vivado_overlay_build_step(
    config: HardwareToolchainConfig,
    *,
    overlay_tcl: Path,
    build_tcl: Path = Path("scripts/dau_build.tcl"),
    vivado_settings: Path | None,
) -> ToolStep:
    script = vivado_overlay_build_script(
        work_root=config.work_root,
        overlay_tcl=overlay_tcl,
        build_tcl=build_tcl,
        vivado_settings=vivado_settings,
        vivado_executable=config.vivado_executable,
        vivado_invocation=config.vivado_invocation,
        vivado_mount_root=config.vivado_mount_root,
    )
    return ToolStep(
        "vivado-overlay-build",
        ("bash", "-lc", script),
        required_executable=(
            config.vivado_executable if config.vivado_invocation == "source-only" or Path(config.vivado_executable).is_absolute() else None
        ),
        executable_override="model.vivado",
    )


def validate_vivado_artifacts_step(
    config: HardwareToolchainConfig,
    *,
    manifest_path: Path,
    command_plan_path: Path,
    project_manifest_path: Path | None = None,
    executable: str | Sequence[str] = "dau-build",
) -> ToolStep:
    from dau_build.config import model_overrides

    command_prefix = [executable] if isinstance(executable, str) else list(executable)
    fields: dict[str, Path] = {"work_root": config.work_root, "manifest_path": manifest_path, "command_plan_path": command_plan_path}
    if project_manifest_path is not None:
        fields["project_manifest_path"] = project_manifest_path
    return ToolStep("validate-vivado-artifacts", (*command_prefix, f"task={VALIDATE_TASK_NAME}", *model_overrides(fields)))


def hardware_smoke_step(smoke_command: str) -> ToolStep:
    """A post-programming smoke check supplied by the caller. dau-build is
    public and never imports the private DAU packages, so it carries no smoke
    payload of its own — inject one (e.g. from a private config overlay) via
    the plan's ``smoke_command`` field."""
    return ToolStep("driver-hardware-smoke", ("sh", "-c", smoke_command))


def _smoke_steps(smoke_command: str | None) -> tuple[ToolStep, ...]:
    return () if smoke_command is None else (hardware_smoke_step(smoke_command),)


def flash_step(config: HardwareToolchainConfig, *, vivado_settings: Path | None) -> ToolStep:
    # a persistent write through the composed programmer (Vivado hw_server for
    # a flash board, openFPGALoader -f for a JTAG board) — the selector, not a
    # hardcoded backend. An SPI-boot board (spi_boot_buswidth set) always
    # takes the vivado cfgmem path: a raw-bit -f write leaves its
    # configuration memory-dead, and the JTAG programmer refuses it anyway.
    if config.spi_boot_buswidth not in (None, 1) and config.programmer is None:
        from dau_build.programmers import VivadoHwServerProgrammer

        # the programmer itself refuses an external bitstream (flash.tcl
        # programs the work tree's generated image) — the guard covers every
        # route, including an explicitly composed vivado-hwserver programmer
        return VivadoHwServerProgrammer(vivado_settings=vivado_settings).program_step(config, mode="persistent")
    return config.resolve_programmer(vivado_settings=vivado_settings).program_step(config, mode="persistent")


def thunderbolt_hold_step(config: HardwareToolchainConfig, *, dau_utils_root: Path | None = None, python: str = "python3") -> ToolStep:
    return ToolStep(
        "thunderbolt-hold",
        _runtime_pm_argv(config, "hold")
        if dau_utils_root is None
        else ("sh", "-c", _local_runtime_pm_script(config, "hold", dau_utils_root, python)),
        required_executable=config.required_host_access("runtime_pm_executable") if dau_utils_root is None else python,
        executable_override="platform.host_access.runtime_pm_executable" if dau_utils_root is None else "plan.python",
    )


def thunderbolt_release_step(config: HardwareToolchainConfig, *, dau_utils_root: Path | None = None, python: str = "python3") -> ToolStep:
    return ToolStep(
        "thunderbolt-release",
        _runtime_pm_argv(config, "release")
        if dau_utils_root is None
        else ("sh", "-c", _local_runtime_pm_script(config, "release", dau_utils_root, python)),
        required_executable=config.required_host_access("runtime_pm_executable") if dau_utils_root is None else python,
        executable_override="platform.host_access.runtime_pm_executable" if dau_utils_root is None else "plan.python",
    )


def jtag_detect_step(config: HardwareToolchainConfig) -> ToolStep | None:
    # optional: None when the composed programmer has no separate detect step
    return config.resolve_programmer().detect_step(config)


def detect_steps(config: HardwareToolchainConfig) -> tuple[ToolStep, ...]:
    """The composed programmer's detect step, or ``()`` when it has none —
    so a plan can splat it and skip a detect-less programmer (e.g. Vivado)."""
    step = jtag_detect_step(config)
    return () if step is None else (step,)


def program_volatile_step(config: HardwareToolchainConfig) -> ToolStep:
    return config.resolve_programmer().program_step(config)


def _privileged_sh(config: HardwareToolchainConfig, name: str, script: str) -> ToolStep:
    """A privileged ``sh -c`` step, prefixed with the host's escalation
    (e.g. ``sudo``) so the sysfs/config-space write runs as root. ``sudo``
    fronts the whole ``sh -c`` so the shell REDIRECT executes as root too
    (``sudo sh -c 'echo 1 > …'``, never ``sudo echo … >`` which redirects as
    the caller)."""
    return ToolStep(name, (*config.privilege_prefix, "sh", "-c", script))


def remove_endpoint_step(config: HardwareToolchainConfig) -> ToolStep:
    remove_path = f"/sys/bus/pci/devices/{config.required_host_access('endpoint_bdf')}/remove"
    return _privileged_sh(config, "remove-endpoint", f"test ! -e {remove_path} || echo 1 > {remove_path}")


def remove_bridge_step(config: HardwareToolchainConfig) -> ToolStep:
    """Remove the endpoint's upstream bridge so the rescan that follows
    finds it again and programs its windows (``rescan_removes_bridge``)."""
    remove_path = f"/sys/bus/pci/devices/{config.required_host_access('reset_bridge_bdf')}/remove"
    return _privileged_sh(config, "remove-bridge", f"echo 1 > {remove_path}")


def pci_global_rescan_step() -> ToolStep:
    return ToolStep("pci-global-rescan", ("sh", "-c", "echo 1 > /sys/bus/pci/rescan"))


def pci_rescan_step(config: HardwareToolchainConfig) -> ToolStep:
    # a privileged sysfs write, escalated with the host's prefix like the
    # other rescan/remove steps
    return _privileged_sh(config, "pci-rescan", _pci_rescan_script(config.required_host_access("rescan_bdfs")))


def pm_hold_path_step(config: HardwareToolchainConfig) -> ToolStep:
    """Runtime-PM hold over the endpoint AND every bridge above it, as safe
    prep — tolerant when the endpoint is absent (recovering a wedged device
    must not abort here).

    Holding the endpoint alone is not enough, and the reason is the next
    step: the ladder REMOVES the endpoint, which takes its sysfs node with
    it and therefore the only thing holding it awake. On a hot-plug path
    (Thunderbolt) the bridges above then suspend and cut power to the card,
    the FPGA loses its configuration, and the programmer fails with `TDO is
    stuck at 0` (observed on a Thunderbolt-attached board). The bridges
    must be held BEFORE the endpoint goes away and must stay held across the
    reprogram, so they are held here rather than per-device.

    The path is held BY PATTERN, not by an explicit BDF list, and that
    choice is load-bearing. The runtime-PM tool exits non-zero when any
    named device is missing, so naming the bridges would abort this step
    exactly when the card has lost power and the hot-plug tunnel has
    collapsed — the wedged board this step's tolerance exists to recover,
    and one the JTAG programmer could still reach because it runs over USB
    and needs no PCIe at all. Pattern discovery is tolerant by construction:
    a device that is gone is never discovered, so it contributes no missing
    write. A platform that declares no patterns holds nothing extra here,
    which is the behaviour it had before.
    """
    bdf = config.required_host_access("endpoint_bdf")
    patterns = tuple(config.required_host_access("runtime_pm_patterns"))
    quoted_bdf = shlex.quote(str(bdf))
    hold_endpoint = shlex.join((config.required_host_access("runtime_pm_executable"), "hold", "--device", str(bdf)))
    # tolerate ONLY an absent endpoint (recovering a wedged device); a hold
    # failure with the device present propagates — proceeding into a
    # reprogram without the PM hold is exactly the wedge class this guards
    endpoint_script = f"if [ -e /sys/bus/pci/devices/{quoted_bdf} ]; then {hold_endpoint}; else echo 'pm hold skipped (device absent)'; fi"
    if not patterns:
        script = endpoint_script
    else:
        script = f"{shlex.join(_runtime_pm_argv(config, 'hold'))} && {{ {endpoint_script}; }}"
    return ToolStep(
        "pm-hold-path",
        (*config.privilege_prefix, "sh", "-c", script),
        required_executable=config.required_host_access("runtime_pm_executable"),
        executable_override="platform.host_access.runtime_pm_executable",
        executable_requires_absolute=bool(config.privilege_prefix),
    )


def deadman_arm_step(config: HardwareToolchainConfig, *, timeout_s: int = 180) -> ToolStep:
    """Arm the forced-reboot deadman over the risky PCIe window (the default
    timeout is policy: long enough for a reprogram and rescan, short enough
    that a wedged host comes back without anyone present). The
    matching disarm step runs ONLY on plan success: the executor stops on
    the first failure and never reaches it, so a wedge self-recovers by
    reboot to the SPI-resident design (timeout is SECONDS)."""
    return ToolStep(
        "deadman-arm",
        (config.required_host_access("deadman_executable"), "arm", "--timeout", str(timeout_s)),
        required_executable=config.required_host_access("deadman_executable"),
        executable_override="platform.host_access.deadman_executable",
    )


def deadman_disarm_step(config: HardwareToolchainConfig) -> ToolStep:
    # deliberately NOT named *release: the failure path's cleanup pass runs
    # only *release steps, and the deadman must stay armed on failure
    return ToolStep(
        "deadman-disarm",
        (config.required_host_access("deadman_executable"), "disarm"),
        required_executable=config.required_host_access("deadman_executable"),
        executable_override="platform.host_access.deadman_executable",
    )


def secondary_bus_reset_step(config: HardwareToolchainConfig) -> ToolStep:
    """Secondary-bus reset (PERST# equivalent) on the endpoint's direct
    upstream bridge: after a volatile reprogram the endpoint enumerates but
    its register block stays dead until the bus reset re-inits the PCIe
    core. The bridge BDF is a measured bench fact (host_access)."""
    bridge = shlex.quote(str(config.required_host_access("reset_bridge_bdf")))
    # && chaining: a setpci failure must fail the STEP (a trailing sleep's
    # exit status would otherwise mask it and let the plan reach the disarm)
    script = f"setpci -s {bridge} BRIDGE_CONTROL=40:40 && sleep 0.6 && setpci -s {bridge} BRIDGE_CONTROL=00:40 && sleep 1.5"
    return _privileged_sh(config, "secondary-bus-reset", script)


def lspci_endpoint_step(config: HardwareToolchainConfig) -> ToolStep:
    return ToolStep("lspci-endpoint", ("sh", "-c", _lspci_endpoint_script(config)))


def _runtime_pm_argv(config: HardwareToolchainConfig, mode: str) -> tuple[str, ...]:
    argv = [config.required_host_access("runtime_pm_executable"), mode]
    for pattern in config.required_host_access("runtime_pm_patterns"):
        argv.extend(("--pattern", pattern))
    return tuple(argv)


def _lspci_endpoint_script(config: HardwareToolchainConfig, bridge_bdfs: Sequence[str] | None = None) -> str:
    if bridge_bdfs is None:
        bridge_bdfs = config.required_host_access("rescan_bdfs")
    expected_id = shlex.quote(config.required_host_access("expected_endpoint_id").lower())
    expected_slot = shlex.quote(config.lspci_slot)
    retry_rescan = _pci_rescan_script(bridge_bdfs)

    # the diagnostic dmesg filter follows THIS board's slots. It used to name
    # one board's endpoint and bridge literally, so every other board's
    # failure dump silently filtered out the lines about itself.
    def _bus_device(bdf: str) -> str:
        # 0000:04:00.0 -> 04:00, the form dmesg lines carry for both
        return bdf.removeprefix("0000:").rsplit(".", 1)[0]

    slot_patterns = [_bus_device(config.required_host_access("endpoint_bdf"))]
    reset_bridge = config.reset_bridge_bdf
    if reset_bridge:
        slot_patterns.append(_bus_device(reset_bridge))
    dmesg_filter = shlex.quote("|".join(("pci", "pcie", "xdma", "10ee", "xilinx", *dict.fromkeys(slot_patterns))))
    return " ".join(
        (
            f"endpoint_output=$(lspci -Dnn -d {expected_id} || true);",
            'if test -n "$endpoint_output";',
            "then printf '%s\\n' \"$endpoint_output\"; exit 0; fi;",
            "for attempt in 1 2 3; do",
            retry_rescan + ";",
            f"endpoint_output=$(lspci -Dnn -d {expected_id} || true);",
            'if test -n "$endpoint_output";',
            "then printf '%s\\n' \"$endpoint_output\"; exit 0; fi;",
            "done;",
            f"echo expected PCI endpoint {expected_id} after rescan, but none was found >&2;",
            f"echo expected slot: {expected_slot} >&2;",
            "lspci -tv >&2 || true;",
            f"dmesg -T 2>/dev/null | tail -80 | grep -Ei {dmesg_filter} >&2 || true;",
            "exit 1",
        )
    )


def _pci_rescan_script(bridge_bdfs: Sequence[str]) -> str:
    bridge_list = " ".join(shlex.quote(bdf) for bdf in bridge_bdfs)
    if not bridge_list:
        return "echo 1 > /sys/bus/pci/rescan"
    return (
        f"for bdf in {bridge_list}; "
        "do test ! -w /sys/bus/pci/devices/$bdf/rescan || "
        "echo 1 > /sys/bus/pci/devices/$bdf/rescan; "
        "done && echo 1 > /sys/bus/pci/rescan"
    )


def _local_runtime_pm_script(config: HardwareToolchainConfig, mode: str, dau_utils_root: Path, python: str) -> str:
    argv = [python, "-c", "from dau_utils.pci_runtime_pm import main; raise SystemExit(main())", mode]
    for pattern in config.required_host_access("runtime_pm_patterns"):
        argv.extend(("--pattern", pattern))
    return f"PYTHONPATH={shlex.quote(str(dau_utils_root))} {shlex.join(argv)}"


def _work_path(work_root: Path, path: Path) -> Path:
    if path.is_absolute():
        return path
    return work_root / path


def _refuse_unsafe_sync(source: Path, destination: Path) -> None:
    """``rsync --delete`` into the wrong place removes whatever is there. The
    two roots must be distinct, not nested, and neither the filesystem root
    nor a home directory."""
    # Path("") is Path("."): an unset root is the current directory, and an
    # rsync --delete into it empties whatever the command runs from
    if source == Path(".") or destination == Path("."):
        raise ValueError("shell staging needs both a source_shell_root and a work_root; an empty or '.' path is refused")
    src = source.expanduser().resolve()
    dst = destination.expanduser().resolve()
    if src == dst:
        raise ValueError(f"shell staging source and work root are the same directory: {src}")
    if src in dst.parents or dst in src.parents:
        raise ValueError(f"shell staging refuses nested roots: {src} and {dst}")
    for name, path in (("source_shell_root", src), ("work_root", dst)):
        if path == Path(path.anchor) or path == Path.home().resolve():
            raise ValueError(f"shell staging refuses {name}={path}: a filesystem root or home directory")


def _directory_argument(path: Path) -> str:
    return str(path).rstrip("/") + "/"


def _stage_shell_script(*, source_shell_root: Path, work_root: Path) -> str:
    _refuse_unsafe_sync(source_shell_root, work_root)
    argv = ["rsync", "-a", "--delete", "--delete-excluded"]
    for pattern in SHELL_STAGE_EXCLUDES:
        argv.extend(("--exclude", pattern))
    argv.extend((_directory_argument(source_shell_root), _directory_argument(work_root)))
    return f"mkdir -p {shlex.quote(str(work_root.parent))} && {shlex.join(argv)}"


def _execute_steps(steps: Sequence[ToolStep]) -> int:
    return execute_plan_steps(steps)


def format_plan_steps(steps: Sequence[ToolStep]) -> str:
    return "\n".join(f"{step.name}\t{step.command_line}" for step in steps)


def device_lock_dir() -> Path:
    """The USER-PRIVATE runtime directory the device locks live in:
    ``$XDG_RUNTIME_DIR/dau`` (the standard per-user, 0700, tmpfs runtime
    location) when set, else ``~/.dau/locks``. User-private by design — a
    bench is single-operator, so serializing the operator's own processes is
    the requirement; a user-private dir (not world-writable ``/tmp``) has no
    predictable-path symlink or ``fs.protected_regular`` attack surface, and
    unlike ``tempfile.gettempdir()`` it is stable for that user."""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    return Path(runtime) / "dau" if runtime else Path.home() / ".dau" / "locks"


def device_lock_path(endpoint_bdf: str) -> Path:
    """The advisory lock path for a device, keyed on its endpoint BDF, in
    the user-private runtime dir. The BDF is lower-cased before keying so
    equivalent spellings (``0000:0A:00.0`` / ``0000:0a:00.0``) map to ONE
    lock — differing keys would silently defeat serialization."""
    slug = re.sub(r"[^0-9a-zA-Z]+", "-", endpoint_bdf.lower()).strip("-")
    return device_lock_dir() / f"dau-hw-{slug}.lock"


def _run_plan_steps(steps: Sequence[ToolStep]) -> int:
    for index, step in enumerate(steps):
        print(f"+ {step.command_line}", flush=True)
        result = subprocess.run(step.argv, check=False)
        if result.returncode != 0:
            for cleanup_step in steps[index + 1 :]:
                if cleanup_step.name.endswith("release"):
                    print(f"+ {cleanup_step.command_line}", flush=True)
                    subprocess.run(cleanup_step.argv, check=False)
            return result.returncode
    return 0


def _require_step_executables(steps: Sequence[ToolStep]) -> None:
    for step in steps:
        executable = step.required_executable
        if executable is None:
            continue
        if step.executable_requires_absolute and not Path(executable).is_absolute():
            raise RuntimeError(
                f"required executable {executable!r} for plan step {step.name!r} cannot be safely resolved "
                f"through its privileged command prefix; set {step.executable_override}=<absolute-path>"
            )
        if shutil.which(executable) is None:
            raise RuntimeError(
                f"required executable {executable!r} for plan step {step.name!r} could not be resolved; "
                f"set {step.executable_override}=<absolute-path>"
            )


def execute_plan_steps(steps: Sequence[ToolStep], *, endpoint_bdf: str | None = None) -> int:
    """Run a hardware plan's steps in order. When ``endpoint_bdf`` is given,
    the whole run is serialized under an advisory lock keyed on that device
    (a board is one exclusive resource: no two plan runs from the operator's
    processes may remove/reset/program the same endpoint at once). Without it
    (a device-less plan) the steps run unserialized."""
    _require_step_executables(steps)
    if endpoint_bdf is None:
        return _run_plan_steps(steps)
    import fcntl

    lock = device_lock_path(endpoint_bdf)
    lock.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # mkdir(mode=) is umask-masked and only applied to newly-created leaves;
    # force 0700 on the lock dir so a permissive umask can't leave it group/
    # world-writable (another account could then swap the lock out from under
    # O_NOFOLLOW, which only guards the final component)
    try:
        lock.parent.chmod(0o700)
    except OSError:
        pass  # not the owner / racing peer — flock still coordinates
    # O_NOFOLLOW: refuse to follow a symlink at the lock path (the dir is
    # user-private, so this is belt-and-braces)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            return _run_plan_steps(steps)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


class HardwarePlan(BaseModel):
    """A hardware-session plan selected from the ``plan`` config group. Each is
    a polymorphic model owning its required fields; ``HardwarePlanTask``
    delegates to ``compose`` — there is no plan ``Literal`` or dict-of-lambdas
    dispatch."""

    model_config = ConfigDict(frozen=True)

    # A plan that programs an existing image takes it from a built shell
    # manifest (status and digest verified, the exact bytes snapshotted), never
    # from a bare path; only recovery accepts a raw bitstream, because the
    # image it loads is the SPI-resident fallback, not a build under test.
    programs_bitstream: ClassVar[bool] = False
    accepts_raw_bitstream: ClassVar[bool] = False
    # which manifest artifact a programming plan loads: the bitstream, or the
    # cfgmem image an SPI-boot board's flash is written with
    image_role: ClassVar[str] = "bitstream"
    # the plan ends by powering the host off to bring the image up, so nothing
    # can check the device until the host is back
    power_cycles_host: ClassVar[bool] = False

    name: str

    def compose(self, config: HardwareToolchainConfig) -> tuple[ToolStep, ...]:
        raise NotImplementedError


class BuildAndProgramPlan(HardwarePlan):
    name: str = "build-and-program"

    def compose(self, config):
        return build_and_program_plan(config)


class RecoveryPlan(HardwarePlan):
    # loads the fallback image: a raw path, or the work root's last build
    accepts_raw_bitstream = True

    name: str = "recovery"

    def compose(self, config):
        return recovery_plan(config)


class ThunderboltHoldPlan(HardwarePlan):
    name: str = "thunderbolt-hold"

    def compose(self, config):
        return thunderbolt_hold_plan(config)


class ThunderboltReleasePlan(HardwarePlan):
    name: str = "thunderbolt-release"

    def compose(self, config):
        return thunderbolt_release_plan(config)


def sram_program_plan(config: HardwareToolchainConfig, *, deadman_timeout_s: int = 180, verify_command: str | None = None) -> tuple[ToolStep, ...]:
    """The proven volatile (SRAM) reprogram ladder, safe order: PM hold ->
    deadman arm -> sysfs remove -> volatile program -> secondary-bus reset ->
    global rescan + settle -> endpoint verify [-> injected device verify] ->
    deadman disarm. Every step exists for a bench-discovered reason; the
    disarm runs only when everything before it succeeded."""
    steps = [
        pm_hold_path_step(config),
        deadman_arm_step(config, timeout_s=deadman_timeout_s),
        remove_endpoint_step(config),
        program_volatile_step(config),
        secondary_bus_reset_step(config),
    ]
    if config.rescan_removes_bridge:
        steps.append(remove_bridge_step(config))
    steps += [
        # && chaining: a failed rescan write must fail the step, not be
        # masked by the settle sleep's exit status
        _privileged_sh(config, "pci-global-rescan-settle", "echo 1 > /sys/bus/pci/rescan && sleep 4"),
        lspci_endpoint_step(config),
    ]
    if verify_command:
        # an injected device-level verify (e.g. a register-magic probe from a
        # package that owns the device API) — the enumeration check above is
        # necessary but not sufficient
        steps.append(ToolStep("verify-device", ("sh", "-c", verify_command)))
    steps.append(deadman_disarm_step(config))
    return tuple(steps)


class SramProgramPlan(HardwarePlan):
    programs_bitstream = True

    name: str = "sram-program"
    deadman_timeout_s: int = 180
    verify_command: str | None = None

    def compose(self, config):
        return sram_program_plan(config, deadman_timeout_s=self.deadman_timeout_s, verify_command=self.verify_command)


def program_cfgmem_step(config: HardwareToolchainConfig) -> ToolStep:
    """Write the configuration flash of an SPI-boot board with the build's
    cfgmem image (written by the build with the board's SPI bus width and
    config rate), over JTAG through openFPGALoader's SPI bridge. The bridge
    is named explicitly: the binary's compiled-in path is where it was built,
    which on a bench host need not exist."""
    # openFPGALoader names a part without the speed grade
    part = config.required_host_access("fpga_part").rsplit("-", 1)[0]
    return ToolStep(
        "program-cfgmem",
        (
            config.openfpgaloader_executable,
            "-c",
            config.required_host_access("jtag_cable"),
            "--fpga-part",
            part,
            "-B",
            config.required_host_access("spi_bridge_bitstream"),
            "-f",
            str(config.bitstream),
        ),
        required_executable=config.openfpgaloader_executable,
        executable_override="model.openfpgaloader",
    )


def cold_power_cycle_step(config: HardwareToolchainConfig, *, wake_after_s: int) -> ToolStep:
    """Power the host off with an RTC alarm set to wake it ``wake_after_s``
    later. An SPI-boot board loads its flash only at power-on, and a warm
    reboot is not enough on every host (the link can fail to train), so a
    flash takes effect through a full power cycle."""
    script = f"rtcwake -m no -s {int(wake_after_s)} && systemctl poweroff"
    return _privileged_sh(config, "cold-power-cycle", script)


def spi_flash_plan(config: HardwareToolchainConfig, *, deadman_timeout_s: int = 1200, wake_after_s: int = 60) -> tuple[ToolStep, ...]:
    """Flash an SPI-boot board and bring the new image up: deadman arm ->
    sysfs remove (the host stops touching the endpoint before the bridge
    replaces the running design) -> cfgmem write -> cold power cycle.

    There is no disarm and no device verify in the plan. On success the host
    powers off, which ends the deadman with it, and the verify belongs after
    the boot, against the BUILD_ID the new image advertises. On a failure the
    deadman stays armed and reboots the host; the flash may then be partly
    written, which JTAG can always rewrite."""
    return (
        deadman_arm_step(config, timeout_s=deadman_timeout_s),
        remove_endpoint_step(config),
        program_cfgmem_step(config),
        cold_power_cycle_step(config, wake_after_s=wake_after_s),
    )


class SpiFlashPlan(HardwarePlan):
    programs_bitstream = True
    image_role = "cfgmem"
    power_cycles_host = True

    name: str = "spi-flash"
    deadman_timeout_s: int = 1200
    wake_after_s: int = 60

    def compose(self, config):
        if config.spi_boot_buswidth is None:
            raise ValueError("plan spi-flash writes the configuration flash of an SPI-boot board; this platform declares no spi_boot_buswidth")
        return spi_flash_plan(config, deadman_timeout_s=self.deadman_timeout_s, wake_after_s=self.wake_after_s)


class FlashPlan(HardwarePlan):
    programs_bitstream = True

    name: str = "flash"
    dau_utils_root: Path | None = None
    python: str = "python3"
    vivado_settings: Path | None = None  # this host's settings64.sh; None runs vivado from PATH without sourcing one

    def compose(self, config):
        return flash_plan(config, dau_utils_root=self.dau_utils_root, python=self.python, vivado_settings=self.vivado_settings)


class ValidateBitstreamPlan(HardwarePlan):
    programs_bitstream = True

    name: str = "validate-bitstream"
    smoke_command: str | None = None
    dau_utils_root: Path | None = None
    python: str = "python3"

    def compose(self, config):
        return validate_bitstream_plan(
            config,
            smoke_command=self.smoke_command,
            dau_utils_root=self.dau_utils_root,
            python=self.python,
        )


class LocalBuildAndProgramPlan(HardwarePlan):
    name: str = "local-build-and-program"
    # sourced from the composed host group (host=hosts/<name>) by the plan
    # config; a direct plan.dau_core_root=... override wins
    dau_core_root: Path | None = None
    source_shell_root: Path | None = None
    dau_utils_root: Path | None = None
    overlay_tcl: Path = Path("scripts/dau_overlay.tcl")
    smoke_command: str | None = None
    python: str = "python3"
    vivado_settings: Path | None = None  # this host's settings64.sh; None runs vivado from PATH without sourcing one
    overlay_definition: VivadoOverlayDefinition | None = None

    def compose(self, config):
        if self.dau_core_root is None:
            raise ValueError("dau_core_root is required: select host=hosts/<name> (a host config group entry) or set plan.dau_core_root=...")
        return local_build_and_program_plan(
            config,
            dau_core_root=self.dau_core_root,
            source_shell_root=self.source_shell_root,
            dau_utils_root=self.dau_utils_root,
            overlay_tcl=self.overlay_tcl,
            smoke_command=self.smoke_command,
            python=self.python,
            vivado_settings=self.vivado_settings,
            overlay_definition=self.overlay_definition,
        )


for _plan_cls in (
    HardwarePlan,
    BuildAndProgramPlan,
    RecoveryPlan,
    ThunderboltHoldPlan,
    ThunderboltReleasePlan,
    FlashPlan,
    ValidateBitstreamPlan,
    LocalBuildAndProgramPlan,
):
    _plan_cls.model_rebuild()
