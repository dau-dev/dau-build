"""Report parsing against the duck-typed core surface, with no provider installed.

dau-build is PUBLIC and resolves cores through the ccflow registry rather
than by importing a provider, so everything it asks of a core definition is
an interface a third party can satisfy. These tests ask for exactly that
interface and nothing else -- the integration suite beside them needs the
real registry and skips without it, which left the parts of the report that
only a provider exercises untested wherever the provider is absent, i.e. in
this repository's own CI.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dau_build.synthesize_cores import CoreEnvelopeReport, SynthesizeCoresTask, write_points_option

_UTIL_RPT = """
+----------------------------+------+-------+-----------+-------+
| Site Type                  | Used | Fixed | Available | Util% |
+----------------------------+------+-------+-----------+-------+
| Slice LUTs*                | 1295 |     0 |    133800 |  0.97 |
| Slice Registers            | 1196 |     0 |    267600 |  0.45 |
| Block RAM Tile             |    0 |     0 |       365 |  0.00 |
| DSPs                       |    0 |     0 |       740 |  0.00 |
+----------------------------+------+-------+-----------+-------+
"""
_TIMING_RPT = "Slack (MET) :             4.350ns  (required time - arrival time)\n"

_DIGEST = "1:" + "a" * 64


@dataclass
class _Point:
    part: str = "xc7a200tfbg484-2"
    clock_ns: float = 8.0
    params: dict = field(default_factory=lambda: {"K": 8})
    lut: int = 1295
    ff: int = 1196
    bram36: float = 0.0
    dsp: int = 0


@dataclass
class _Param:
    default: int = 8


@dataclass
class _Core:
    """The whole surface ``parse_reports`` reads off a core."""

    name: str = "stand-in"
    module: str = "dau_stand_in"
    resources: Any = None
    parameters: dict = field(default_factory=dict)
    measured_from: str | None = None
    closure_digest: str = _DIGEST

    def hdl_closure_digest(self, resolve) -> str:
        assert resolve is not None, "the resolver is what closes the dependency graph"
        return self.closure_digest

    def resource_measurement(self, *, part: str, clock_ns: float, params) -> _Point:
        """Resolve one exact measurement, or refuse. The PROVIDER owns this
        lookup -- which is the point: a coordinate names one physical
        measurement, and only the side that wrote the coordinates knows how
        two spellings of it compare. Declared defaults are filled before
        params are matched, and the clock is compared to the picosecond
        because it is derived (1000 / MHz) and gets written both ways."""
        requested = {name: spec.default for name, spec in self.parameters.items()}
        requested.update(params)
        for point in self.resources:
            if point.part == part and abs(point.clock_ns - clock_ns) <= 1e-3 and dict(point.params) == requested:
                return point
        raise LookupError(f"{self.name}: nothing measured at part={part!r}, clock_ns={clock_ns!r}, params={requested!r}")


def _reports(tmp_path: Path) -> None:
    (tmp_path / "dau_stand_in.util.rpt").write_text(_UTIL_RPT)
    (tmp_path / "dau_stand_in.timing.rpt").write_text(_TIMING_RPT)


def _resolve(name):
    return None


def test_a_run_reports_the_digest_of_what_it_read(tmp_path: Path) -> None:
    _reports(tmp_path)
    core = _Core(resources=(_Point(),), parameters={"K": _Param()})
    report = SynthesizeCoresTask.parse_reports(
        core, output_root=tmp_path, part="xc7a200tfbg484-2", clock_period_ns=8.0, params={"K": 8}, resolve=_resolve
    )
    assert report.measured_from == _DIGEST
    assert report.registered_matches is True
    # nothing stamped: no comparison, which is not the same as a match
    assert report.registered_measured_from_matches is None


def test_an_ultrascale_report_counts_clbs(tmp_path: Path) -> None:
    """An UltraScale utilization report names its LUT and register rows by
    CLB where a 7-series one names them by slice."""
    (tmp_path / "dau_stand_in.util.rpt").write_text(_UTIL_RPT.replace("Slice LUTs* ", "CLB LUTs*   ").replace("Slice Registers", "CLB Registers  "))
    (tmp_path / "dau_stand_in.timing.rpt").write_text(_TIMING_RPT)
    report = SynthesizeCoresTask.parse_reports(_Core(), output_root=tmp_path)
    assert (report.lut, report.ff) == (1295, 1196)


def test_without_a_resolver_no_digest_is_claimed(tmp_path: Path) -> None:
    """A digest is a claim about which files a run read. Without the registry
    view that closes the dependency graph there is nothing to claim."""
    _reports(tmp_path)
    report = SynthesizeCoresTask.parse_reports(_Core(), output_root=tmp_path)
    assert report.measured_from is None
    assert report.registered_measured_from_matches is None


def test_a_stamp_is_compared_on_its_own_axis(tmp_path: Path) -> None:
    """The two comparisons answer different questions, so a stamp mismatch has
    to be visible even when every number reproduces exactly."""
    _reports(tmp_path)
    core = _Core(resources=(_Point(),), parameters={"K": _Param()}, measured_from=_DIGEST)
    agreed = SynthesizeCoresTask.parse_reports(
        core, output_root=tmp_path, part="xc7a200tfbg484-2", clock_period_ns=8.0, params={"K": 8}, resolve=_resolve
    )
    assert agreed.registered_matches is True and agreed.registered_measured_from_matches is True

    stale = _Core(resources=(_Point(),), parameters={"K": _Param()}, measured_from="1:" + "b" * 64)
    flagged = SynthesizeCoresTask.parse_reports(
        stale, output_root=tmp_path, part="xc7a200tfbg484-2", clock_period_ns=8.0, params={"K": 8}, resolve=_resolve
    )
    assert flagged.registered_matches is True, "the numbers still reproduce"
    assert flagged.registered_measured_from_matches is False, "and the RTL behind them is not what was stamped"


def test_a_stamp_is_reported_even_where_the_numbers_are_not_compared(tmp_path: Path) -> None:
    """An override run measures a coordinate the registry does not carry. That
    coordinate still has to be recorded against something."""
    _reports(tmp_path)
    core = _Core(resources=(_Point(),), parameters={"K": _Param()})
    report = SynthesizeCoresTask.parse_reports(core, output_root=tmp_path, compare=False, resolve=_resolve)
    assert report.registered_matches is None
    assert report.measured_from == _DIGEST


def test_two_spellings_of_one_clock_still_find_the_measured_point(tmp_path: Path) -> None:
    """A drift report that cannot see drift is worse than no drift report.

    The 150 MHz tier is DERIVED (1000 / 150 = 6.666666666666667), so the
    registry carries it written both ways -- 6.66667 on most cores, 6.667 on
    others -- while the XDC this task writes rounds both to `-period 6.667`.
    One physical constraint. An exact float comparison found no point for the
    cores carrying the other spelling, and no point reports no comparison,
    which rolls up as `envelope_drift=none` however far the numbers moved.
    """
    _reports(tmp_path)
    core = _Core(resources=(_Point(clock_ns=6.667),), parameters={"K": _Param()})

    at_the_other_spelling = SynthesizeCoresTask.parse_reports(
        core, output_root=tmp_path, part="xc7a200tfbg484-2", clock_period_ns=6.66667, params={"K": 8}
    )
    assert at_the_other_spelling.registered_matches is True

    moved = _Core(resources=(_Point(clock_ns=6.667, lut=999),), parameters={"K": _Param()})
    drifted = SynthesizeCoresTask.parse_reports(moved, output_root=tmp_path, part="xc7a200tfbg484-2", clock_period_ns=6.66667, params={"K": 8})
    assert drifted.registered_matches is False, "drift at the other spelling of the same clock must be visible"


def test_a_neighbouring_clock_tier_is_still_a_different_point(tmp_path: Path) -> None:
    """The tolerance is a picosecond, and real tiers are more than a
    nanosecond apart, so admitting two spellings of one clock must not admit
    the 8 ns point as an answer for the 6.667 ns one."""
    _reports(tmp_path)
    core = _Core(resources=(_Point(clock_ns=8.0),), parameters={"K": _Param()})

    report = SynthesizeCoresTask.parse_reports(core, output_root=tmp_path, part="xc7a200tfbg484-2", clock_period_ns=6.66667, params={"K": 8})

    assert report.registered_matches is None, "an unmeasured clock tier is no comparison, not a match"


def test_a_default_valued_parameter_need_not_be_spelled_out(tmp_path: Path) -> None:
    """The registered coordinate carries every declared parameter, so a
    caller that passes only its OVERRIDES must still resolve to the point it
    ran at -- otherwise the run that changed nothing is the run nobody
    compares."""
    _reports(tmp_path)
    core = _Core(resources=(_Point(params={"K": 8}),), parameters={"K": _Param(default=8)})

    report = SynthesizeCoresTask.parse_reports(core, output_root=tmp_path, part="xc7a200tfbg484-2", clock_period_ns=8.0, params={})

    assert report.registered_matches is True


def _report(
    name: str = "widget", *, lut: int = 10, wns_ns: float | None = 1.25, met: bool | None = True, measured_from: str = "1:abc"
) -> CoreEnvelopeReport:
    return CoreEnvelopeReport(name=name, module=f"dau_{name}", lut=lut, ff=20, bram36=0.5, dsp=1, wns_ns=wns_ns, met=met, measured_from=measured_from)


def test_a_run_writes_its_points_as_a_config_option(tmp_path: Path) -> None:
    import yaml

    path = write_points_option(tmp_path, part="xc7z020clg400-1", clock_ns=8.0, runs=[(_report(), {"K": 8})])

    assert path == tmp_path / "points" / "xc7z020clg400-1.yaml"
    # the option composes at points.<part>, beside any other selected option
    assert path.read_text().startswith("# @package points.xc7z020clg400-1\n")
    option = yaml.safe_load(path.read_text())
    assert option["_target_"] == "dau_core.cores.ResourcePoints"
    assert option["cores"]["widget"] == {
        "resources": [
            {
                "part": "xc7z020clg400-1",
                "clock_ns": 8.0,
                "timing": "met",
                "wns_ns": 1.25,
                "params": {"K": 8},
                "lut": 10,
                "ff": 20,
                "bram36": 0.5,
                "dsp": 1,
            }
        ],
        "measured_from": "1:abc",
    }


def test_later_runs_add_points_and_replace_a_repeated_coordinate(tmp_path: Path) -> None:
    import yaml

    part = "xc7z020clg400-1"
    write_points_option(tmp_path, part=part, clock_ns=8.0, runs=[(_report(), {"K": 8})])
    write_points_option(tmp_path, part=part, clock_ns=8.0, runs=[(_report(lut=99), {"K": 16}), (_report("other"), {})])
    write_points_option(tmp_path, part=part, clock_ns=5.0, runs=[(_report(wns_ns=-0.2, met=False), {"K": 8})])
    path = write_points_option(tmp_path, part=part, clock_ns=8.0, runs=[(_report(lut=11), {"K": 8})])

    cores = yaml.safe_load(path.read_text())["cores"]
    assert sorted(cores) == ["other", "widget"]
    points = {(point["clock_ns"], point["params"]["K"]): (point["lut"], point["timing"]) for point in cores["widget"]["resources"]}
    assert points == {(8.0, 16): (99, "met"), (5.0, 8): (10, "violated"), (8.0, 8): (11, "met")}


def test_points_from_other_hdl_are_dropped_when_a_core_is_measured_again(tmp_path: Path) -> None:
    import yaml

    part = "xc7z020clg400-1"
    write_points_option(tmp_path, part=part, clock_ns=8.0, runs=[(_report(), {"K": 8})])
    path = write_points_option(tmp_path, part=part, clock_ns=8.0, runs=[(_report(measured_from="1:def"), {"K": 16})])

    widget = yaml.safe_load(path.read_text())["cores"]["widget"]
    assert widget["measured_from"] == "1:def"
    assert [point["params"] for point in widget["resources"]] == [{"K": 16}]


def test_an_unclocked_point_records_no_clock(tmp_path: Path) -> None:
    import yaml

    path = write_points_option(tmp_path, part="xc7z020clg400-1", clock_ns=8.0, runs=[(_report(wns_ns=None, met=None), {})])

    (point,) = yaml.safe_load(path.read_text())["cores"]["widget"]["resources"]
    assert "clock_ns" not in point and "timing" not in point and "wns_ns" not in point
