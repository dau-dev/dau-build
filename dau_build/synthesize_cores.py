"""Per-core out-of-context characterization through the registry.

``SynthesizeCoresTask`` resolves cores from the ccflow registry
(``/dau-core/<core-name>``, the dau-core lernaplugin's config tree), plans
one out-of-context Vivado synthesis per core (dependency-closed sources,
``-generic`` values from the core's declared ``ParameterSpec`` defaults
merged with task overrides, the platform part, a ``create_clock`` at the
job clock), and writes the tcl + a command-plan runner under
``output_root``. With ``execute=true`` (where vivado is installed — the
synthesis host) it runs the plan and parses each utilization/timing report
into a resource-envelope summary, flagging drift against the envelope
registered in the core registry, and records the points as an option of the
``points`` config group under ``output_root``. Envelope numbers enter the
registry only from this task — never from hand-run synthesis.

Each report also carries ``measured_from``: the digest of the HDL closure
the run actually read, which is what the registry records beside the numbers
so a later edit to that RTL is a test failure rather than a discovery. It is
reported here because this is the only place that knows it honestly — a
digest written by anything other than the process that ran Vivado is a claim
about a measurement nobody took.
"""

# NOTE: no `from __future__ import annotations` — ccflow's Flow.call
# inspects the real annotation objects on __call__ (the build_steps pattern)
import re
import shlex
import subprocess
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType

from ccflow import BaseModel, Flow, NullContext
from pydantic import Field, field_serializer, field_validator

from dau_build.build_steps import BuildCallableModel, BuildStepError, BuildStepResult
from dau_build.platforms import PlatformDefinition

__all__ = ("CoreEnvelopeReport", "SynthesizeCoresTask", "write_points_option")

_REGISTRY_PREFIX = "/dau-core/"
_REGISTRY_GROUP = "dau-core"


class CoreEnvelopeReport(BaseModel):
    """One core's parsed OOC result, comparable to its registered envelope."""

    name: str
    module: str
    lut: int
    ff: int
    bram36: float
    dsp: int
    wns_ns: float | None = None  # None: characterized unclocked
    met: bool | None = None
    registered_matches: bool | None = None  # None: no envelope registered, or overrides changed the shape
    # the digest of the HDL closure this run actually read, which is what the
    # registry records beside the numbers as `measured_from`. Reported so the
    # transcriber pastes what was measured rather than re-deriving it.
    measured_from: str | None = None  # None: the core model does not offer a closure digest
    registered_measured_from_matches: bool | None = None  # None: nothing stamped to compare against


def _registered_point(definition, *, part: str | None, clock_period_ns: float | None, params):
    """The registered measurement this run corresponds to, or None when the
    registry carries no point at this coordinate.

    A measurement surface is resolved by the REGISTRY'S OWN lookup
    (``resource_measurement``), not by a second implementation of it here.
    The second implementation disagreed with the first on coordinates that
    name the same physical point: it compared the clock period with ``==``
    where the registry compares to the picosecond, and it took ``params``
    as given where the registry fills declared defaults first.

    The clock half is not hypothetical. The registry spells the 150 MHz tier
    ``6.66667`` on most of the cores that carry it and ``6.667`` on at least
    one, and the XDC this task writes rounds both to ``-period 6.667`` -- one
    physical constraint, two spellings. A run at either spelling therefore
    found NO point for the cores carrying the other, and no point is reported
    as no comparison, which rolls up as ``envelope_drift=none``. A drift
    report that cannot see drift is worse than no drift report.

    A core with no recorded points has nothing to compare against.
    """
    if not definition.resources:
        return None
    # every axis must match. A missing clock is NOT a wildcard: once a
    # core carries both an 8 ns and a 10 ns point for the same part and
    # params, a wildcard silently picks whichever was written first and
    # reports drift against the wrong one. (An UNCLOCKED point answers for
    # any clock by the registry's own rule; that is the registry's call.)
    if params is None or clock_period_ns is None or part is None:
        return None
    try:
        return definition.resource_measurement(part=part, clock_ns=clock_period_ns, params=params)
    except LookupError:
        # the registry's own "unmeasured coordinate" refusal: this run
        # measured something nobody recorded, which is not drift
        return None


def core_registry():
    """The composed ``/dau-core`` subregistry.

    Resolved through the ccflow ``ModelRegistry``, never by importing
    the core package: dau-build is public and must not depend on a
    private one. A core provider registers its config tree on the
    shared hydra searchpath (``hydra.lernaplugins``), and this task
    reads whatever the application composed — including overrides.

    When the subregistry is absent the group is composed by name off
    that searchpath. If no provider is installed, that composition
    fails and the task refuses; it never falls back to a direct import.
    """
    from ccflow import ModelRegistry

    registry = ModelRegistry.root()
    subregistry = registry.models.get(_REGISTRY_GROUP)
    if subregistry is not None:
        return subregistry
    from .config import compose_config

    try:
        composed = compose_config([f"+{_REGISTRY_GROUP}=cores"])
        # `+group=option` does NOT fail when the group is absent from the
        # searchpath -- hydra simply assigns the literal STRING "cores" to a
        # new key. Loading that string yields an empty registry and the
        # failure then surfaces as a KeyError on the group name, which reads
        # like a composition bug and sent one investigation to the wrong
        # library entirely. Check the shape and name the real cause.
        from omegaconf import DictConfig, OmegaConf

        group = composed.cfg.get(_REGISTRY_GROUP)
        if not isinstance(group, DictConfig):
            raise BuildStepError(
                f"the {_REGISTRY_GROUP!r} config group is not on the hydra searchpath: "
                f"composing it produced {type(group).__name__} {group!r} rather than a group. "
                "A provider package registers its config tree through the 'hydra.lernaplugins' "
                "entry point, which is only consumed when the 'lerna' searchpath plugin is "
                "installed -- check that `import hydra_plugins.lerna` succeeds, then that the "
                "provider is installed"
            )
        # load into a DETACHED registry, never the root. Registering the
        # group on the root would make a later full compose by the core
        # package collide on a name this task put there, so whether an
        # application's own composition works would depend on whether it
        # ran a build task first.
        scratch = ModelRegistry(name=f"{_REGISTRY_GROUP}-synthesize-cores")
        scratch.load_config(OmegaConf.create({_REGISTRY_GROUP: group}))
        loaded = scratch.models.get(_REGISTRY_GROUP)
        if loaded is None or not loaded.models:
            raise BuildStepError(
                f"the {_REGISTRY_GROUP!r} group composed but loaded no cores; the provider's config tree is present but empty or malformed"
            )
        return loaded
    except BuildStepError:
        raise
    except Exception as exc:
        raise BuildStepError(
            f"no {_REGISTRY_PREFIX} registry is composed and the {_REGISTRY_GROUP!r} config group "
            f"could not be composed off the hydra searchpath ({type(exc).__name__}: {exc}); "
            "install a core provider or compose its group"
        ) from exc
    subregistry = registry.models.get(_REGISTRY_GROUP)
    if subregistry is None:
        raise BuildStepError(f"the {_REGISTRY_GROUP!r} config group composed but registered no cores")
    return subregistry


def other_core_registries() -> tuple:
    """The composed registry groups besides ``/dau-core``. Another package's
    cores are an ordinary config group, ``/<group>/<core-name>``, and are
    here only when a defaults list or an override selected that group:
    nothing looks for groups that were not composed."""
    from ccflow import ModelRegistry

    return tuple(group for name, group in ModelRegistry.root().models.items() if name != _REGISTRY_GROUP and hasattr(group, "models"))


def lookup_core(name: str):
    """A core by name: dau-core's own first, then the other composed groups."""
    return next((found for registry in core_registries() if (found := registry.models.get(name)) is not None), None)


def resolve_core_definition(entry: str):
    group, _, name = entry.removeprefix("/").partition("/")
    if not entry.startswith("/") or not group or not name or "/" in name:
        raise BuildStepError(f"core entry {entry!r} is not a /<group>/<name> registry path such as /dau-core/<name>")
    if group == _REGISTRY_GROUP:
        registry = core_registry()
    else:
        from ccflow import ModelRegistry

        registry = ModelRegistry.root().models.get(group)
        if registry is None:
            raise BuildStepError(f"core entry {entry!r} names the group {group!r}, which is not composed; select it, for example +{group}=cores")
    definition = registry.models.get(name)
    if definition is None:
        raise BuildStepError(f"unknown core {entry!r}")
    if definition.kind.value == "package":
        # a SystemVerilog package is not a synthesizable top; it rides
        # along as a dependency of the cores that import it
        raise BuildStepError(f"core {entry!r} is a package, not a synthesizable top; select the cores that depend on it")
    return definition


def core_registries() -> tuple:
    return (core_registry(), *other_core_registries())


def core_sources(definition, registries: tuple, *, root: Path) -> tuple[Path, ...]:
    """Dependency-closed source paths for one core, in registry order.

    Walks the model's own ``depends`` and ``source_path()`` surface rather
    than calling into the provider package, for the same reason
    :func:`core_registry` does. Generated cores are read from the directory
    this build rendered them into under ``root``.
    """
    selected: dict[str, object] = {}

    def visit(name: str) -> None:
        model = next((found for registry in registries if (found := registry.models.get(name)) is not None), None)
        if model is None:
            raise BuildStepError(f"core {name!r} is a declared dependency but is not in the registry")
        for dependency in model.depends:
            visit(dependency)
        selected.setdefault(name, model)

    visit(definition.name)
    # dau-core's own first: another package's core depends on them, never the reverse
    ordered = [model for registry in registries for name, model in registry.models.items() if selected.get(name) is model]
    from .render_cores import RENDER_DIRNAME

    return tuple(model.source_path(rendered_into=root / RENDER_DIRNAME) for model in ordered)


def write_points_option(root: Path, *, part: str, clock_ns: float, runs: list[tuple[CoreEnvelopeReport, Mapping[str, int]]]) -> Path:
    """Record measured points as ``<root>/points/<part>.yaml``, an option of
    the ``points`` config group that dau-core reads (``ResourcePoints``).

    ``root`` is then a config directory: ``--config-dir <root>
    +points=<part>`` prices the measured cores on ``part`` without editing
    the package that declares them. A later run into the same ``root`` adds
    to the file and replaces a point measured again at the same coordinate.
    """
    import yaml

    path = root / "points" / f"{part}.yaml"
    cores = (yaml.safe_load(path.read_text()) or {}).get("cores", {}) if path.exists() else {}
    for report, params in runs:
        point: dict = {"part": part}
        if report.wns_ns is not None:
            point.update(clock_ns=clock_ns, timing="met" if report.met else "violated", wns_ns=report.wns_ns)
        point.update(params=dict(params), lut=report.lut, ff=report.ff, bram36=report.bram36, dsp=report.dsp)
        entry = cores.setdefault(report.name, {"resources": []})
        if entry.get("measured_from") != report.measured_from:
            # points measured from other HDL describe another circuit
            entry["resources"] = []
        if report.measured_from is not None:
            entry["measured_from"] = report.measured_from
        entry["resources"] = [
            kept
            for kept in entry["resources"]
            if (kept["part"], kept.get("clock_ns"), kept["params"]) != (point["part"], point.get("clock_ns"), point["params"])
        ] + [point]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"# @package points.{part}\n# Measured by dau-build task=tasks/build/synthesize-cores.\n"
        + yaml.safe_dump({"_target_": "dau_core.cores.ResourcePoints", "cores": cores}, sort_keys=False)
    )
    return path


def core_generics(definition, overrides: Mapping[str, int | str]) -> dict[str, int]:
    """The core's declared parameter defaults with ``overrides`` applied;
    an override of a parameter the core does not declare is rejected."""
    values = {name: spec.default for name, spec in definition.parameters.items()}
    unknown = set(overrides) - set(values)
    if unknown:
        raise BuildStepError(f"core {definition.name!r} declares no parameter {sorted(unknown)}; declared: {sorted(values) or 'none'}")
    for name, value in overrides.items():
        spec = definition.parameters[name]
        _validate_override(definition.name, name, value, spec)
        # a tool takes the integer, never the spelling: `-generic
        # FIELD_WIDTH=int32` is not something vivado can elaborate
        values[name] = spec.normalize(value)
    return values


def resolve_core_definitions(entries) -> list:
    """Registry definitions for a list of `/dau-core/<name>` entries."""
    return [resolve_core_definition(entry) for entry in entries]


class SynthesizeCoresTask(BuildCallableModel):
    # registry paths (`/dau-core/<core-name>`; bare core names accepted)
    cores: tuple[str, ...]
    output_root: Path
    # part source: explicit `part` wins, else the composed `platform=` group
    platform: PlatformDefinition | None = None
    part: str | None = None
    # clock source: explicit `clock_period_ns` wins, else the composed
    # platform's job clock
    clock_period_ns: float | None = None
    # per-core `-generic` overrides, keyed by core name then parameter name;
    # an override of a parameter the core does not declare is rejected.
    # A value may be an int or a type spelling ("int32", "q16.16") for the
    # parameters a core declares as element types -- the registry decides
    # which, so this annotation must not pre-empt it by demanding an int.
    parameters: Mapping[str, Mapping[str, int | str]] = Field(default_factory=lambda: MappingProxyType({}))
    # per-core clock port when it is not the core contract's `clk`
    # (identity-axil's s_axi_aclk); empty string = combinational, no clock
    # constraint and no timing report
    clock_ports: Mapping[str, str] = Field(default_factory=lambda: MappingProxyType({}))
    # run the plan (the synthesis host has vivado); false = handoff only
    execute: bool = False
    vivado: str = "vivado"

    @field_validator("parameters", "clock_ports")
    @classmethod
    def _read_only(cls, value: Mapping) -> Mapping:
        return MappingProxyType({key: MappingProxyType(dict(item)) if isinstance(item, Mapping) else item for key, item in value.items()})

    @field_serializer("parameters", "clock_ports")
    def _serialize_map(self, value: Mapping) -> dict:
        return {key: dict(item) if isinstance(item, Mapping) else item for key, item in value.items()}

    @Flow.call
    def __call__(self, context: NullContext) -> BuildStepResult:  # noqa: ARG002 (ccflow requires the name `context`)
        definitions = [self._resolve_core(entry) for entry in self.cores]
        if not definitions:
            raise BuildStepError("no cores selected; pass model.cores=[/dau-core/<name>,...]")
        part = self._part()
        clock_ns = self._clock_period_ns()
        # resolve once: relative output_root (./ooc) plus a subprocess cwd
        # would otherwise double the prefix inside vivado
        root = self.output_root.resolve()
        root.mkdir(parents=True, exist_ok=True)
        # A generated core has no checked-in file and refuses its source path
        # until rendered. Render here rather than making the caller remember:
        # synthesizing one from a stale render, or from parameters nobody
        # recorded, is exactly what the refusal exists to prevent.
        from .render_cores import render_generated_cores

        render_generated_cores(definitions, root=root)
        scripts = [self._stage_core(definition, part=part, clock_ns=clock_ns, root=root) for definition in definitions]
        plan_path = self._write_plan(scripts, root=root)
        if not self.execute:
            return BuildStepResult(
                step="synthesize-cores",
                message=(
                    f"dau-build-synthesize-cores\tcores={','.join(d.name for d in definitions)} part={part} "
                    f"clock_ns={clock_ns} output_root={root} plan={plan_path} status=handoff-written"
                ),
            )
        reports = [
            self._run_and_parse(definition, script, part=part, clock_ns=clock_ns, root=root) for definition, script in zip(definitions, scripts)
        ]
        points_path = write_points_option(
            root, part=part, clock_ns=clock_ns, runs=[(report, self._generics(definition)) for report, definition in zip(reports, definitions)]
        )
        drift = [report.name for report in reports if report.registered_matches is False]
        # a SEPARATE field from envelope_drift, because it answers a separate
        # question: the numbers can reproduce exactly while the registry still
        # has no idea which RTL they came from
        stamp_drift = [report.name for report in reports if report.registered_measured_from_matches is False]
        summary = " ".join(
            f"{r.name}:lut={r.lut},ff={r.ff},bram36={r.bram36},dsp={r.dsp},"
            + (f"wns={r.wns_ns:+.3f},{'met' if r.met else 'VIOLATED'}" if r.wns_ns is not None else "unclocked")
            + (f",measured_from={r.measured_from}" if r.measured_from is not None else "")
            for r in reports
        )
        return BuildStepResult(
            step="synthesize-cores",
            message=(
                f"dau-build-synthesize-cores\tcores={','.join(d.name for d in definitions)} part={part} "
                f"clock_ns={clock_ns} output_root={root} {summary} "
                f"envelope_drift={','.join(drift) if drift else 'none'} "
                f"measured_from_drift={','.join(stamp_drift) if stamp_drift else 'none'} points={points_path} status=synthesized"
            ),
        )

    def _core_registry(self):
        return core_registry()

    def _registries(self) -> tuple:
        return core_registries()

    def _resolve_core(self, entry: str):
        return resolve_core_definition(entry)

    def _part(self) -> str:
        if self.part is not None:
            return self.part
        part = self.platform.part if self.platform is not None else None
        if part:
            return part
        raise BuildStepError("no part selected; pass model.part=... or compose a platform= group")

    def _clock_period_ns(self) -> float:
        if self.clock_period_ns is not None:
            return self.clock_period_ns
        if self.platform is not None:
            return 1000.0 / self.platform.effective_job_clock_mhz()
        raise BuildStepError("no clock selected; pass model.clock_period_ns=... or compose a platform= group")

    def _generics(self, definition) -> dict[str, int]:
        return core_generics(definition, self.parameters.get(definition.name, {}))

    def _sources_for(self, definition, *, root: Path) -> tuple[Path, ...]:
        return core_sources(definition, self._registries(), root=root)

    def _stage_core(self, definition, *, part: str, clock_ns: float, root: Path) -> Path:
        sources = self._sources_for(definition, root=root)
        generics = self._generics(definition)
        generic_args = "".join(f" -generic {name}={value}" for name, value in generics.items())
        reads = "\n".join(f"read_verilog -sv {_tcl_path(path)}" for path in sources)
        # the clock rides an XDC read BEFORE synth_design so synthesis itself
        # is clock-constrained (a create_clock after synth_design would leave
        # synthesis unconstrained and only time the report); a core whose
        # clock_ports entry is "" is combinational — no constraint, no timing
        clock_port = self.clock_ports.get(definition.name, "clk")
        util_rpt = root / f"{definition.module}.util.rpt"
        lines = [reads]
        if clock_port:
            xdc = root / f"{definition.module}.ooc.xdc"
            xdc.write_text(f"create_clock -period {clock_ns:.3f} -name clk [get_ports {clock_port}]\n")
            lines.append(f"read_xdc -mode out_of_context {_tcl_path(xdc)}")
        # every source directory is an include path. Vivado is expected to
        # resolve a header sitting beside its includer, but "expected to" is a
        # 35-minute remote build away from being found out, and the flag costs
        # nothing when the include would have resolved anyway. Verilator needs
        # the same thing said explicitly, so the two toolchains agree here.
        include_dirs = " ".join(_tcl_path(path) for path in sorted({source.parent for source in sources}))
        lines.append(f"synth_design -top {definition.module} -part {part} -mode out_of_context -include_dirs [list {include_dirs}]{generic_args}")
        lines.append(f"report_utilization -file {_tcl_path(util_rpt)}")
        if clock_port:
            timing_rpt = root / f"{definition.module}.timing.rpt"
            lines.append(f"report_timing_summary -max_paths 1 -delay_type max -file {_tcl_path(timing_rpt)}")
        tcl = "\n".join(lines) + "\n"
        script = root / f"{definition.module}.ooc.tcl"
        script.write_text(tcl)
        return script

    def _write_plan(self, scripts: list[Path], *, root: Path) -> Path:
        lines = ["#!/bin/sh", "set -e"]
        for script in scripts:
            lines.append(shlex.join(self._vivado_argv(script, root=root)))
        plan = root / "synthesize-cores.sh"
        plan.write_text("\n".join(lines) + "\n")
        plan.chmod(0o755)
        return plan

    def _vivado_argv(self, script: Path, *, root: Path) -> list[str]:
        stem = script.stem.removesuffix(".ooc")
        return [
            self.vivado,
            "-mode",
            "batch",
            "-source",
            str(script),
            "-log",
            f"{root / stem}.log",
            "-journal",
            f"{root / stem}.jou",
        ]

    def _run_and_parse(self, definition, script: Path, *, part: str, clock_ns: float, root: Path) -> CoreEnvelopeReport:
        completed = subprocess.run(
            self._vivado_argv(script, root=root),
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode != 0:
            raise BuildStepError(
                f"vivado failed for {definition.name} (exit {completed.returncode}); see {root / script.stem.removesuffix('.ooc')}.log"
            )
        return self.parse_reports(
            definition,
            output_root=root,
            clocked=bool(self.clock_ports.get(definition.name, "clk")),
            compare=True,
            part=part,
            clock_period_ns=clock_ns,
            params=self._generics(definition),
            resolve=lookup_core,
        )

    @staticmethod
    def parse_reports(
        definition,
        *,
        output_root: Path,
        clocked: bool = True,
        compare: bool = True,
        part: str | None = None,
        clock_period_ns: float | None = None,
        params: Mapping[str, int] | None = None,
        resolve=None,
    ) -> CoreEnvelopeReport:
        """Parse a core's utilization (and, when clocked, timing) reports into
        an envelope report and compare it against the registered one.

        ``params`` are the module parameters the build actually used. A core
        carrying MEASUREMENT POINTS is keyed by (part, clock, params), so the
        comparison must match all three — a surface with several points at one
        part and clock would otherwise compare against whichever happened to
        be first, and report drift against a different parameter's numbers.
        Without ``params`` such a core is not compared at all, because there
        is no way to tell which point the build corresponds to. Resolving
        that coordinate is the PROVIDER's (``resource_measurement``): only
        the side that wrote the coordinates knows when two spellings of one
        name the same physical point (:func:`_registered_point`).

        ``resolve`` maps a core name to its definition, which is what closing
        the HDL dependency graph needs. Given one, the report also carries the
        digest of the closure this run READ, and whether the registry's
        ``measured_from`` stamp agrees with it. That second comparison answers
        a question the numbers cannot: ``registered_matches`` says the numbers
        still reproduce, while the stamp says whether the registry knows which
        RTL produced them. A run whose numbers match a stamp recorded against
        DIFFERENT sources matched by luck."""
        util = (output_root / f"{definition.module}.util.rpt").read_text()
        # a 7-series report counts slices, an UltraScale one CLBs
        lut = _util_value(util, r"(?:Slice|CLB) LUTs\*?")
        ff = _util_value(util, r"(?:Slice|CLB) Registers")
        bram = _util_float(util, r"Block RAM Tile")
        dsp = _util_value(util, r"DSPs")
        wns = None
        met = None
        if clocked:
            timing = (output_root / f"{definition.module}.timing.rpt").read_text()
            slack = re.search(r"Slack \((MET|VIOLATED)\)\s*:\s*(-?[\d.]+)ns", timing)
            if slack is None:
                raise BuildStepError(f"no slack line in {definition.module}.timing.rpt")
            wns = float(slack.group(2)) if slack.group(1) == "MET" else -abs(float(slack.group(2)))
            met = slack.group(1) == "MET"
        # Drift is checked against the point measured for THIS part and clock.
        # A core may carry several measurement points; comparing against
        # another part's numbers is the cross-part fallback the registry
        # exists to prevent, so an unmeasured coordinate reports "no
        # comparison" rather than a mismatch against the wrong board.
        registered = definition.resources
        matches = None
        if compare and registered is not None:
            point = _registered_point(definition, part=part, clock_period_ns=clock_period_ns, params=params)
            if point is not None:
                matches = (point.lut, point.ff, point.bram36, point.dsp) == (lut, ff, bram, dsp)
        # The stamp is reported whether or not the numbers are being compared:
        # an override run measures a coordinate the registry does not carry,
        # and its digest is still the one that coordinate must be recorded
        # with. Only the COMPARISON needs something registered to compare to.
        measured_from = definition.hdl_closure_digest(resolve) if resolve is not None else None
        stamp_matches = None
        if measured_from is not None and definition.measured_from is not None:
            stamp_matches = definition.measured_from == measured_from
        return CoreEnvelopeReport(
            name=definition.name,
            module=definition.module,
            lut=lut,
            ff=ff,
            bram36=bram,
            dsp=dsp,
            wns_ns=wns,
            met=met,
            registered_matches=matches,
            measured_from=measured_from,
            registered_measured_from_matches=stamp_matches,
        )


def _tcl_path(path: Path) -> str:
    """Brace-quote a filesystem path for generated tcl (spaces survive)."""
    return "{" + str(path) + "}"


def _validate_override(core_name: str, name: str, value, spec) -> None:
    """Enforce the registry's declared constraints by ASKING the registry.

    This used to restate the rules -- choices, positive, minimum/maximum,
    multiple_of, power_of_two -- which made dau-build a second, silently
    diverging authority on what a parameter accepts. It diverged: when
    parameters gained element types, a spelling like ``int32`` was a valid
    value everywhere except here, where the copy still demanded an int, so
    the type vocabulary worked from a config file and not from the CLI.

    ``ParameterSpec.violation`` is the one implementation; a provider that
    declares parameters exposes it.
    """
    violation = spec.violation(value)
    if violation is not None:
        raise BuildStepError(f"core {core_name!r} parameter {name!r} {violation}")


def _util_value(report: str, label: str) -> int:
    return int(_util_cell(report, label))


def _util_float(report: str, label: str) -> float:
    return float(_util_cell(report, label))


def _util_cell(report: str, label: str) -> str:
    match = re.search(rf"^\|\s*{label}\s*\|\s*([\d.]+)\s*\|", report, re.MULTILINE)
    if match is None:
        raise BuildStepError(f"no '{label}' row in utilization report")
    return match.group(1)
