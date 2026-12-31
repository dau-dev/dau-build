# Config group reference

The packaged Hydra config tree is `dau_build/config`. Each subdirectory is a
Hydra **config group**; selecting an option from a group is a CLI override of
the form `<group>=<option-path>`. Options are addressed by their path relative
to the group directory, so a file at `config/task/tasks/sim/simulate.yaml` is
selected with `task=tasks/sim/simulate`.

The base config `config/base.yaml` declares the groups and their defaults:

```yaml
defaults:
  - _self_
  - optional task: null
  - optional step: null
  - optional platform: null
  - optional backend: null
  - optional driver: null
  - optional memory: null
  - optional simulator: null
  - optional spec: null
  - optional plan: null
  - optional design: null
```

Every group is `optional … null`: nothing is selected unless
you override it. A run selects `task=` to populate `model`, and may add `spec=`, `backend=`, `driver=`, `memory=`,
`simulator=`, `platform=`, `host=` and `plan=`.

Each option file begins with a `# @package <key>` directive that places its
content under that top-level key. Tasks and steps use `# @package model`; the
other groups use their singular key (`# @package backend`, and so on).

| Group       | `@package` key | Instantiated model                        | Selects                                                  |
| ----------- | -------------- | ----------------------------------------- | -------------------------------------------------------- |
| `task`      | `model`        | a `…Task` `ccflow.CallableModel`          | The unit of work to run.                                 |
| `spec`      | `spec`         | `dau_build.build_spec.BuildSpec`          | The build spec a task works on.                          |
| `backend`   | `backend`      | a `SynthesisEngine` (e.g. `VivadoEngine`) | The synthesis engine.                                    |
| `driver`    | `driver`       | `dau_build.build_config.DriverConfig`     | The host driver (OS + transport) in the resolved config. |
| `memory`    | `memory`       | `dau_build.build_config.MemoryConfig`     | The build-time staging buffers in the resolved config.   |
| `simulator` | `simulator`    | a `Simulator` (e.g. `VerilatorSimulator`) | The simulator (used by `SimulateTask`).                  |
| `platform`  | `platform`     | `dau_build.platforms.PlatformDefinition`  | The full physical platform definition.                   |
| `plan`      | `plan`         | a `HardwarePlan` (e.g. `RecoveryPlan`)    | The hardware-session plan (`HardwarePlanTask`).          |
| `host`      | `host`         | `dau_build.build_config.HostConfig`       | The build host's source checkout roots (none packaged).  |
| `design`    | `design`       | (none packaged)                           | Reserved; registered by extension packages.              |

## `task`

Packaged options (`task=<path>`):

```text
tasks/build/build-shell-project
tasks/build/build-vivado-artifacts
tasks/build/overlay-build
tasks/build/render-cores
tasks/build/synthesize
tasks/build/synthesize-cores
tasks/hardware/hardware-plan
tasks/sim/simulate
tasks/spec/build
tasks/spec/inspect
tasks/spec/validate
tasks/stage/stage-shell
tasks/stage/stage-vivado-overlay
tasks/stage/stage-vivado-project
tasks/validate/validate-vivado-artifacts
```

Fields per task are in the [task catalog](tasks-and-steps.md).

## `spec`

`spec=specs/identity` composes `dau_build.build_spec.BuildSpec` into the `spec`
key; tasks read it through `spec: ${oc.select:spec,null}`, and it is the only
way a task receives a spec. Your own spec is an option in a `--config-dir`
overlay (`<dir>/spec/specs/<name>.yaml` with the `_target_` and the fields).
The packaged `specs/identity` option has `base_dir: examples/identity`, so it
resolves only when run from the dau-build repository root.

## `backend`

`backend=backends/<name>` composes a synthesis engine into the `backend` key.
`SynthesizeTask` uses it as the engine (default `backends/vivado`); other
tasks use its `name` and `invocation` as the resolved-config backend label.

| Option            | Model           | Fields                                    | Description                           |
| ----------------- | --------------- | ----------------------------------------- | ------------------------------------- |
| `backends/vivado` | `VivadoEngine`  | `name`, `invocation`                      | Vivado handoff (FPGA bitstream flow). |
| `backends/yosys`  | `YosysEngine`   | `name`, `invocation`, `frontend`, `yosys` | Open-source synthesis; runs in CI.    |
| `backends/none`   | `BackendConfig` | `name`, `invocation`                      | No engine; a dry-run label.           |

The engines are polymorphic `SynthesisEngine` models, so every field is a
Hydra override: `backend=backends/yosys backend.frontend=slang`, or
`+backend.<field>=...`. `YosysEngine.frontend` is `verilog` (`read_verilog -sv`)
or `slang` (yosys-slang); `yosys` sets the executable. The
[architecture explanation](../explanation/architecture.md) describes how the
two engines differ.

## `driver` and `memory`

`driver=drivers/<name>` and `memory=memories/<name>` compose a `DriverConfig`
(`os`, `transport`) and a `MemoryConfig` (`host_staging_bytes`,
`device_staging_bytes`) into the resolved build config, taking precedence
over the spec-derived defaults (`drivers/host` = `host`/`xdma`;
`memories/default` = zeros). They appear in the `resolved-config` step and are
the axes a board or platform selects. Override them like any group, for
example `memory=memories/default memory.host_staging_bytes=4096`.

## `simulator`

`simulator=simulators/<name>` composes a `Simulator` model into the
`simulator` key; `SimulateTask` uses it (default `simulators/svparser`).

| Option                 | Model                | Fields                                                                                                            |
| ---------------------- | -------------------- | ----------------------------------------------------------------------------------------------------------------- |
| `simulators/svparser`  | `SvparserSimulator`  | `name`                                                                                                            |
| `simulators/cocotb`    | `CocotbSimulator`    | `name`, `profile`, `profile_manifest`                                                                             |
| `simulators/verilator` | `VerilatorSimulator` | `name`, `profile`, `profile_manifest`, `testbench_path`, `top_module`, `expect_stdout`, `verilator`, `extra_args` |

Like the engines, simulators are polymorphic models configured through
overrides: `simulator=simulators/verilator simulator.profile=<name>`, or
`+simulator.<field>=...`.

## `platform`

`platform=platforms/example/probe` composes
`dau_build.platforms.PlatformDefinition` into the `platform` key. Options live
under `platforms/<vendor>/<board>`.

dau-build ships exactly one, `platforms/example/probe`, and it is a fiction:
internally consistent, plausible for a Kintex-7 x8 XDMA card, measured on
nothing. It is the template you copy and the board dau-build's own tests
build against. Never build a real design with it. Your board belongs in your
package, added through the Hydra search path with no dau-build source change.

A real board's option is the authoritative definition of that board: part
number, program method, `ResourceBudget`, `storage_tiers`, and a `HostLink`
whose `XdmaPersonality.params` are its proven bring-up XCI parameters, quoted
verbatim and in order, so the generated Vivado `CONFIG.*` block matches the
known-good core byte for byte.

`PlatformDefinition` is made of:

- `ResourceBudget` (`lut`, `ff`, `bram36`, `dsp`, and the part facts
  `lutram`, `uram`, `dsp_multiplier_bits` that a model sizing a design
  before it has cores reads).
- `storage_tiers`, each a `StorageTier` (`name`, `technology`,
  `capacity_bytes`, `access`, `persistent`, `bandwidth_bytes_per_s`,
  `mig_prj_xml`, `ddr4`, `processor_port`, `constraints_xdc`); `platform.memory` selects the active shared
  tier. A shared tier is the memory a shell builds, and what it carries
  selects the controller: `mig_prj_xml` a 7-series MIG, `ddr4` an UltraScale
  DDR4 controller, `processor_port` (`ProcessorPort`: `interface`,
  `clock_pin`, `segment`) the DDR of the processor that is the host link's
  bridge, reached through that slave port, and a `technology: bram` tier
  none, because the shell maps its capacity in block RAM.
- `HostLink` (`interface`, `pcie_lanes`, `xdma_personality`, `jtag_axi`,
  `processor`, `expected_link_width`, `expected_link_speed_gts`, `dma_knee_bytes`,
  `job_tail_seconds`, `h2c_bytes_per_s`). The last three are measured on the
  host the board sits in, so a board-on-host option sets them. What the link
  carries selects the bridge a shell builds around: `pcie_lanes` and an
  `xdma_personality` a PCIe XDMA endpoint, and `jtag_axi` (`JtagAxiMasters`:
  `clock_hz`) two JTAG to AXI masters on the oscillator of a board with no
  PCIe endpoint, reached over the programming cable. Such a board's
  constraints place the oscillator on the `board_clk` port and declare the
  clock. `processor` (`ProcessorSystem`: `vlnv`, `params`, `clock_hz`,
  `clock_pin`, `reset_pin`, `register_master`, `register_clock_pin`,
  `register_base`, `external_interfaces`) makes the board's own processor
  system the bridge and the host: its master port reaches the register
  aperture at `register_base`, the shell runs from its fabric clock, and
  the job reaches its DDR through the shared tier's `processor_port`, so a
  shell on such a board has no memory master of the host's and only the DDR
  shell applies. `params` are the IP's `CONFIG.*` properties, applied
  verbatim, and the pin names are data because the vendor's processor IPs
  name them differently. On such a board the host is the board, so its
  option states the last three fields.
- `calibration` (`PlatformCalibration`: `measured_on`, `proven_lane_count`,
  `overlap_batches`, `wide_front_out_width`): the board's measured
  design-point tuning, which pricing reads. A value the board has not
  measured is priced untuned rather than taken from another board.
- The board-level `constraints_xdc`: pin constraint text the shell project
  generators emit behind their banner.
- `lane_placements`: the GT lane swizzle, applied as a pre-`opt_design`
  implementation hook. Empty means the board needs none.
- `placeholders`: names of hardware-derived values not yet measured on the
  board. `require_measured` rejects placeholder boards for real builds while
  config-only generation stays open.
- `programmer`: the `Programmer` model a hardware plan uses when no
  `programmer=` group is composed, for example
  `{_target_: dau_build.programmers.OpenFpgaLoaderProgrammer}` for a JTAG board.
- `host_access` (`HostAccess`: `pci_id`, `endpoint_bdf`, `rescan_bdfs`,
  `runtime_pm_patterns`, `runtime_pm_executable`, `deadman_executable`,
  `jtag_cable`, `reset_bridge_bdf`, `privilege_prefix`,
  `spi_bridge_bitstream`): the bench host's measured access facts. A board
  option leaves this unset; a host option extending the board
  (`platforms/<vendor>/<board>-<host>`, composed from a `--config-dir`) sets
  it. `HardwarePlanTask` composes its toolchain config from these when
  `platform=` is selected; change one for a single run with
  `platform.host_access.<field>=`.

The shell project requests (`MmJobShellRequest`, `MmDdrJobShellRequest`) take
a required `platform`; `part` defaults from the platform.

## `host`

`host=hosts/<name>` composes `dau_build.build_config.HostConfig`: where the
build host keeps its source checkouts (`dau_core_root`, `dau_driver_root`,
`dau_utils_root`). dau-build packages no host options, because checkout
layouts are site-specific; register them from a search-path package or a
`--config-dir` overlay. The stage tasks and hardware plans interpolate their
checkout roots from the composed host, and a direct `<field>=...` override
always takes precedence.

## `plan`

`plan=plans/<name>` composes a `HardwarePlan` model into the `plan` key;
`HardwarePlanTask` delegates to it. Each plan owns its required fields, so
pydantic enforces them rather than a runtime check.

| Option                          | Model                      | Extra fields                                                                                                                                                |
| ------------------------------- | -------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `plans/build-and-program`       | `BuildAndProgramPlan`      | none                                                                                                                                                        |
| `plans/local-build-and-program` | `LocalBuildAndProgramPlan` | `dau_core_root` (from `host=` or `plan.dau_core_root=`), `source_shell_root`, `dau_utils_root`, `overlay_tcl`, `smoke_command`, `python`, `vivado_settings` |
| `plans/validate-bitstream`      | `ValidateBitstreamPlan`    | `smoke_command`, `dau_utils_root`, `python`                                                                                                                 |
| `plans/flash`                   | `FlashPlan`                | `dau_utils_root`, `python`, `vivado_settings`                                                                                                               |
| `plans/sram-program`            | `SramProgramPlan`          | `deadman_timeout_s`, `verify_command`                                                                                                                       |
| `plans/spi-flash`               | `SpiFlashPlan`             | `deadman_timeout_s`, `wake_after_s`                                                                                                                         |
| `plans/recovery`                | `RecoveryPlan`             | none                                                                                                                                                        |
| `plans/thunderbolt-hold`        | `ThunderboltHoldPlan`      | none                                                                                                                                                        |
| `plans/thunderbolt-release`     | `ThunderboltReleasePlan`   | none                                                                                                                                                        |

Configure a plan with `plan.<field>=…`; see
[Program a bitstream on a board](../how-to/program-hardware.md).

## `design`

Declared in the defaults (`optional design: null`) but no option is packaged
in `dau-build`. It is the reserved group for higher-level design and core
compositions registered by extension packages on the search path.

## `callable`

`callable` is a plain key in `base.yaml`, not a group. `callable: /model` tells
ccflow's `cfg_run` which registry entry to run. Override it with
`callable=/<entry>`. The evaluator (`GraphEvaluator` + `MemoryCacheEvaluator`
through `MultiEvaluator`) is wired by `cli.model` in the same file.
