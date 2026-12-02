<!-- SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors -->
<!-- SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later -->

# The partner contract

## Partners

A package, installed beside build-unit, whose own DS engine runs beside a build's and exchanges facts with it.

A partner adds its own options to `build`. A run that gives one of them runs the partner beside the build; a run that does not builds as it would with no partner installed. A build runs beside one partner at most. The partner's engine holds its own facts and writes its own record, and neither engine reads the other's facts: each publishes what the other needs, and `build` carries it across.

*(Source: build_unit/partner.py, build_unit/cli.py)*

## Registering a partner

**`[project.entry-points."build_unit.partners"]`**

A partner names an instance of `build_unit.partner.Plugin` in the entry-point group `build_unit.partners`.

`build` loads every entry point in the group, in name order, when it starts. An entry point that cannot be loaded stops `build` before anything runs:

```text
build: the partner 'bad' (no_such_module:PLUGIN) is installed but cannot be loaded: No module named 'no_such_module'
```

*(Source: build_unit/partner.py, build_unit/cli.py)*

## Plugin

**`class Plugin`**

The partner as `build` finds it.

| Member | Called | Does |
|---|---|---|
| `name` | | The partner's name. |
| `add_arguments(parser)` | when `build` parses its command line | Adds the partner's options to `build`'s `argparse` parser. |
| `selected(args)` | after parsing | Returns `None` when the run did not ask for the partner, and otherwise the name a run with no buildfile is recorded under: the name of the partner's file. |
| `start(args, root, search)` | before the build's graph exists | Returns the partner's `Run`, compiled and ready. `root` is the build root and `search` the `-L` directories. Raises `PartnerError` to refuse the run. |

A run that selects two partners stops with `build: <partner> and <partner> were both asked for; a build runs beside one partner at a time`.

*(Source: build_unit/partner.py, build_unit/cli.py)*

## Run

**`class Run`**

One partner run, asked in this order:

| Member | Called | Does |
|---|---|---|
| `recorder` | | The partner's record, or `None` before `open`. |
| `open(directory, beside)` | after the build's record opens | Starts the partner's record in `directory`, paired with the build's recorder `beside`. |
| `join(build_session)` | before the build's graph is expanded | Returns the `Partner` that carries facts between the two engines. |
| `begin()` | after the graph is expanded, before its closure is walked | The partner states what it needs of the build. Raises `PartnerError` to refuse the build. |
| `finish()` | when the build ends, however it ends | Stops whatever the partner started. Called again, does nothing. |
| `close()` | after the build's record closes | Finishes the partner's record. Called again, does nothing. Raises `RuntimeError` when the record could not be written whole, which fails the build. |

*(Source: build_unit/partner.py, build_unit/cli.py)*

## PartnerError

**`class PartnerError(Exception)`**

A partner's refusal of a run, raised by `Plugin.start` or `Run.begin`.

`build` prints `build: <the error>`, writes no record, and exits 1 before any step runs.

```text
build: bad.wey did not compile:
```

*(Source: build_unit/partner.py, build_unit/cli.py)*

## What the engines exchange

**`build_unit/rules/partner.ds`**

The schemas the two engines publish to each other, declared in one module both import.

A fact one engine publishes is asserted in the other between pumps, and retracted there when it is retracted at its source.

| From | Schema | The scheduler |
|---|---|---|
| the partner | `ExternalStep{id, tool, argv, require, pathname}` | adds the step, `effect: external`, its stdout captured into one output named `id` at `pathname`. |
| the partner | `ExternalOrder{upstream, downstream}` | holds `downstream` until every output of `upstream` exists, without making them its inputs. |
| the partner | `ExternalBefore{step, action}` | holds `step` until everything `action` consumes or follows exists, except `step`'s own output and the other `ExternalBefore` and `ExternalLast` steps of `action`. |
| the partner | `ExternalLast{step, action}` | holds `step` until everything `action` consumes or follows exists, the `ExternalBefore` steps of `action` included, except the other `ExternalLast` steps. |
| the partner | `ExternalHold{step, why}` | holds `step` while the fact stands. |
| the partner | `ExternalFail{why}` | fails the build, logging `build failed: <why>`. |
| the build | `ExternalOutput{step, pathname}` | an `ExternalStep` produced its output. |
| the build | `ExternalFailed{step, exit}` | an `ExternalStep` failed. |
| the build | `ExternalNeeded{step}` | an `ExternalStep` is in the build's closure. |
| the build | `ExternalKnown{step}` | a step an `ExternalHold` names is one of the build's. |
| the build | `BuildStep{step, tool, effect}` | a step of the build's own. |
| the build | `ExternalRan{step, began, ended}` | when a step's command ran, in nanoseconds of wall-clock time. A step answered from the cache has none. |

The rules that turn these into the build's facts are [Rules and the step lifecycle](../tables/rules.md). `publish` is [Actions](inv:author:std:doc#actions/emit-publish).

*(Source: build_unit/rules/partner.ds, build_unit/rules/scheduler.ds, build_unit/partner.py)*

## Compiling a partner's program

**`build_unit.partner.RULES_DIR`**, **`build_unit.loader.stage_root()`**, **`build_unit.loader.stage_libraries(directory, search_paths, buildfiles, libraries)`**, **`build_unit.loader.run_dsc(text, *, label, stage, dialect_file)`**, **`build_unit.names.declare(rules_dir)`**

What a partner compiles its own program with, so it uses the compiler and library resolution a buildfile does.

| Name | Is |
|---|---|
| `RULES_DIR` | The directory holding `partner.ds`, which a partner's program imports. |
| `stage_root()` | The directory compiles stage libraries under ([BUILD_UNIT_SCRATCH](../running/environment.md#build_unit_scratch)). |
| `stage_libraries(directory, search_paths, buildfiles, libraries)` | Writes every library a compile may import into `directory`: a library in `libraries` over one in `buildfiles`, over a `.ds` file in `search_paths`, the first search path first. |
| `run_dsc(text, *, label, stage, dialect_file)` | Runs `dsc compile` on `text` in `stage`, under `dialect_file`, and returns its exit status, the compiled bytes and its stderr. |
| `declare(rules_dir)` | Makes the schemas of the `.ds` modules in `rules_dir` known to `build` by name. A partner calls it once, with the directory its rules ship in. |

*(Source: build_unit/partner.py, build_unit/loader.py, build_unit/names.py)*

## Records

A build beside a partner leaves two records with one name and one time: the build's `.buildstate`, and the partner's own.

```text
world.build.20261111T123244.420Z.buildstate
world.wey.20261111T123244.420Z.weystate
```

A run that selects a partner, names no buildfile, and has none in the build root builds an empty graph: it builds only the steps the partner asks for, and the build's record is named after the partner's file.

*(Source: build_unit/cli.py, build_unit/partner.py)*
