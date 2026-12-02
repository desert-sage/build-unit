<!-- SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors -->
<!-- SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later -->

# The build model

## Buildfiles

**`<name>.build`**

A DS program whose rules describe a build graph as facts.

A buildfile is compiled under the [`build_unit` dialect](../tables/dialect.md), with the scheduler's vocabulary in scope: `Step`, `Output`, `Consumes`, `Product`, `Parameter`, `ParamDefault`, `Cfg`, `Glob`, `GlobMatch`, `Graph`, `Stamp`, `Report`, `CaseFailed`, `Env`, `Capture`, `Materialized`, `Isolated`, `Concurrent`, `Workdir` and `BuildFailed`. Neither the dialect nor the imports are written in the buildfile. A rule that describes the graph matches `Graph`, which the build asserts before anything else, and emits the graph's facts `logical`. Rules, `emit` and string interpolation are [The DS Author's Reference](inv:author:std:doc#index). A buildfile may also be written in [step sugar](sugar.md).

*(Source: build_unit/loader.py, build_unit/rules/scheduler.ds)*

## Products

**`Product{name, pathname, digest}`**

A file the graph knows: its name, where its bytes are, and the SHA-256 of its content.

A product is wired by `name`, read at `pathname` and identified by `digest`. A step's declared output becomes a product when the step succeeds. A product no step outputs is a leaf: a name containing `/` is a source file under the build's source tree, and any other name is a file of that name in the source tree when there is one, and otherwise a program on [`PATH`](../running/environment.md#path).

*(Source: build_unit/rules/scheduler.ds, build_unit/effects.py)*

## Steps

**`Step{id, tool, argv, require, effect}`**

A command the build runs: the program `tool`, invoked as `argv`.

`tool` is a product, so the program's digest is part of the step's key. `argv` is split into words as a POSIX shell splits them and run directly, with no shell: a step that needs a pipeline or a redirect runs `sh -c`. `require` is a space-separated list of capability tokens ([Placement](../running/remote.md#placement)); a step with none runs locally. `effect` is `pure` or `external`, and empty means `pure`.

*(Source: build_unit/rules/scheduler.ds, build_unit/effects.py)*

## Outputs

**`Output{name, step, pathname}`**

A file a step writes: the product `name`, written at `pathname`, relative to the build root.

A step may declare any number of outputs, and each name is unique in the graph. A step that exits 0 and has not written every declared output fails ([Why a build failed](../running/diagnostics.md#why-a-build-failed)).

*(Source: build_unit/rules/scheduler.ds, build_unit/effects.py)*

## Inputs

**`Consumes{step, product}`**

A product a step reads.

A step is not run until every product it consumes exists. The digest of each enters the step's key. A product named `@NAME/<path>` is a file in a [named root](../running/remote.md#named-roots).

*(Source: build_unit/rules/scheduler.ds, build_unit/effects.py)*

## Argument tokens

**`{inputs}`**, **`{inputs:names}`**, **`{outputs}`**, **`{outputs:dir}`**, **`{tool}`**, **`{root:NAME}`**, **`{jobs}`**

Words in a step's `argv` that `build` replaces, before running the step, with paths and numbers it knows.

| Token | Replaced with |
|---|---|
| `{inputs}` | The paths of the products the step consumes, sorted, separated by spaces. |
| `{inputs:names}` | The names of the products the step consumes, sorted, separated by spaces. |
| `{outputs}` | The paths the step's outputs are written at, sorted, separated by spaces. |
| `{outputs:dir}` | The one directory the step's outputs are written in. A step whose outputs are in more than one directory fails. |
| `{tool}` | The path of the step's tool, with `./` in front of a path that has no `/`. |
| `{root:NAME}` | The tree of the [named root](../running/remote.md#named-roots) `NAME`, where the step runs. Replaced at every occurrence. |
| `{jobs}` | The number of parallel jobs the step may take on the host it runs on. Replaced at every occurrence. |

`{jobs}` is the host's online cores, capped at one job per 1.5 GiB of its physical memory, divided by the number of steps the host runs at once, and never less than 1. For a step placed on a host, that number is the host's `[slots]` ([Placement](../running/remote.md#placement)), and the cores and memory are read there with `getconf _NPROCESSORS_ONLN`, `getconf _PHYS_PAGES` and `getconf PAGESIZE`, on the bare host whatever image the step runs in, once per build. For a local step it is the build's `--jobs` width, and the cores and memory are this machine's. A host whose memory cannot be read is counted by its cores; a placed step on a host whose cores cannot be read fails, saying so. The value a step was given is in its `Materialized` argv.

In a DS string a brace begins interpolation, so a buildfile writes a token with doubled braces, `{{outputs}}`. Each token is replaced at its first occurrence in `argv`, except `{root:NAME}` and `{jobs}`, which are replaced at every occurrence. A source's path is the absolute path it was found at; every other path is relative to the step's [working directory](#working-directory). Output paths are under the [variant overlay](../running/variants.md#isolated-graphs) when there is one. The key is made from `argv` before the tokens are replaced. The `argv` that ran is recorded as `Materialized{step, argv}`.

*(Source: build_unit/effects.py, build_unit/jobs.py, build_unit/rules/scheduler.ds)*

## Captured streams

**`Capture{step, stream, output}`**

Writes a step's `stdout` or `stderr` to one of its declared outputs.

`stream` is `stdout` or `stderr`, and `output` names an `Output` of the same step. A `Capture` is part of the step's key.

*(Source: build_unit/rules/scheduler.ds, build_unit/effects.py)*

## Working directory

**`Workdir{step, dir}`**

The directory a step's command runs in, relative to the build root.

Without one, a step runs in the build root. Output and input pathnames stay relative to the build root, and the argument tokens expand relative to the working directory. A `Workdir` is part of the step's key.

*(Source: build_unit/rules/scheduler.ds, build_unit/effects.py)*

## Stamps

**`Stamp{step}`**

Marks a step that produces no file of its own: when it succeeds, `build` writes each of its declared outputs.

Each output is written holding the step's key, as hexadecimal. An output a `Report` of the step names is not written by `build`. A stamp is a product like any other, which other steps can consume.

*(Source: build_unit/rules/scheduler.ds, build_unit/effects.py)*

## Environment and reports

A step's environment is `Env{step, name, val}`, as [A step's environment](../running/environment.md#a-steps-environment) states. A step's test report is `Report{step, format, output}`, as [Test reports](../running/diagnostics.md#test-reports) states.

## Globs

**`Glob{pattern}`**, **`GlobMatch{pattern, name, stem, dir, ext}`**

A file pattern the build expands, before anything runs, into one fact per file it matches.

`pattern` is matched against the files of the build's source tree, and `**` matches any number of directories. Each file matched becomes a `GlobMatch`, in sorted order: `name` is its path relative to the source tree, `dir` its directory (empty at the top), `stem` its file name without the last extension, and `ext` that extension without the dot. A rule that matches `GlobMatch` emits the graph's facts for each file. A pattern that matches no file refuses the build.

*(Source: build_unit/rules/scheduler.ds, build_unit/effects.py)*

## External steps

**`effect: "external"`**

A step whose result depends on something its inputs do not describe.

An external step is never answered from the cache and runs whenever the build needs its outputs. [`--check`](../running/inspecting.md#steps-that-declare-no-inputs) does not report it.

*(Source: build_unit/rules/scheduler.ds, build_unit/effects.py, build_unit/why.py)*

## A graph that fails itself

**`BuildFailed{root}`**

A buildfile may emit `BuildFailed` for a product to fail the build of that product.

*(Source: build_unit/loader.py, build_unit/cli.py)*

## The step key

The SHA-256 a step's cached outputs are filed under: two steps with the same key produce the same outputs.

The key is made from these sections, in this order:

| Section | Folds in |
|---|---|
| `argv` | `argv`, before the tokens are replaced. |
| `tool` | The tool's digest. |
| `in` | The digest of every product the step consumes, sorted. |
| `tc` | The toolchain of the machine running the build: its kernel, C library and DS engine. |
| `env` | The step's `Env` values. |
| `cap` | The step's `Capture` rows. |
| `var` | The [variant tag](../running/variants.md#the-variant-tag). |
| `img` | [`DS_IMAGE`](../running/environment.md#ds_image). |
| `place` | The step's `require` tokens and the images of the targets eligible for it. |
| `wd` | The step's `Workdir`. |
| `out` | The names of the step's outputs. |

`env`, `cap`, `var`, `img`, `place` and `wd` add nothing when empty. The record holds one `KeyPart{step, kind, digest}` per section, the SHA-256 of what the section folded in. A step whose key matches a cache entry whose outputs verify on disk is reused without running.

A step declaring no `Consumes`, and a step with `effect: "external"`, is never reused, whatever its key.

*(Source: build_unit/effects.py, build_unit/rules/scheduler.ds)*
