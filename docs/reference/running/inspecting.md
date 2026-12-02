<!-- SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors -->
<!-- SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later -->

# Inspecting a graph

## Dry run

**`--dry-run`**

Prints the commands a build of the targets would run, in the order the scheduler dispatches them, and runs none.

Each line is `  <step>: <command>`, the command with its tokens expanded. A dry run takes no cache: the plan holds every step in the closure. It leaves no record. It exits 1 when it plans no step, and when the graph has an unsatisfiable input or a stalled step, and writes the cause to stderr:

```text
  unsatisfiable input: no source or step produces nosrc
  step x.txt is stuck: input nosrc is not produced by any step and is not a source
build: --dry-run planned NO steps for x.txt — nothing was dispatchable (a dry run takes no cache, so this is never 'already built')
```

With `--verdict`, a dry run writes no verdict and says so on stderr.

*(Source: build_unit/cli.py)*

## Why a step runs

**`--why`**

Prints, for each step in the targets' closure, whether a build would run it and why, and builds nothing.

A line names the step, a verdict and its reason. Under it, `needed by <step>` names the step that pulled it into the closure, or `needed: produces what you asked for` marks a step producing a requested product, and one `<- <product>` line names each input it declares, or `(no declared inputs)`. A step is decided once its inputs are.

| Verdict | Reason |
|---|---|
| `reused` | `key <digest> unchanged, outputs verified in place` |
| `carried` | `from <revision>: only the revision moved, and the diff touches none of its inputs or guards` ([Carry and protect](carry.md)) |
| `ran` | `effect: external — never cacheable` |
| `ran` | `input <product> is being rebuilt` |
| `ran` | `UNCACHEABLE: declares no Consumes — nothing can invalidate a cache entry, so it will not reuse one` |
| `ran` | why the step key missed, from the table below |
| `?` | `blocked: an input is neither a source nor produced by any step` |

The previous run is the newest record of the same buildfile in `.build/` ([Records and verdicts](verdict.md)). A key that missed is explained against it:

| Reason | When |
|---|---|
| `input <product> digest <before> → <now>` | an input's content changed |
| `input <product> is new`, `input <product> is no longer declared` | the step's declared inputs changed |
| `parameter <name> <before> → <now>`, `parameter <name> is new (<value>)`, `parameter <name> was dropped (was <value>)` | a `-D` parameter changed |
| `its command changed` | `argv` |
| `its tool changed` | the tool's content |
| `the toolchain changed (kernel, libc or engine)` | the host toolchain |
| `its environment changed` | the step's `Env` |
| `what it captures changed` | the step's `Capture` |
| `the coordinator's image changed` | `DS_IMAGE` |
| `where it may run changed (its require, or the images of the targets eligible for it)` | placement |
| `its working directory changed` | the step's `Workdir` |
| `its declared outputs changed` | the step's `Output` set |
| `key <digest> is in the index, but <output> no longer matches it on disk` | a cached output was changed or deleted |
| `key <digest> is not in the index, and there is no earlier run here to compare it with` | no previous run |
| `not keyed in the previous run here (a new step, or outside that run's closure)` | the previous run did not key the step |
| `same key <digest> as the previous run, which left no entry for it (it failed, or did not finish)` | the previous run did not complete the step |

With no previous run, or one carrying no product, the output ends `(no usable prior digests, so a miss cannot name which input moved — first run of this graph here?)`. `--why` leaves no record. The step key's sections are [The build model](../buildfiles/model.md).

*(Source: build_unit/why.py, build_unit/cli.py)*

## Steps that declare no inputs

**`--check`**

Exits 1 when any step in the graph declares no `Consumes` and is not `effect: external`, and builds nothing.

The check covers every step in the graph, not only the targets' closure. It prints `check: OK — all <n> step(s) declare their inputs` and exits 0, or names each step and exits 1:

```text
check: 1 of 1 step(s) declare no Consumes, so nothing you edit can invalidate them and they re-run every time:
  stamp.txt
check: declare each one's inputs, or mark it `effect: "external"` if its result genuinely is not a function of them.
```

*(Source: build_unit/why.py, build_unit/cli.py)*

## Leaves

**`--leaves`**

Prints the leaves of the targets' closure, one per line in sorted order, and builds and hashes nothing.

A leaf is a product the closure reads that no step produces: a source file, or a tool. Glob patterns are expanded first.

*(Source: build_unit/cli.py, build_unit/closure.py)*

## Profile

**`--profile`**

After a build, prints the steps that ran, slowest first, by the time their subprocess took.

The first line is `profile: <n> steps ran, <ms> ms of subprocess in <ms> ms of build`, then up to twelve lines of a step's milliseconds, its share of the build's wall-clock time, and its name. A build in which no step ran prints `profile: no step ran (everything was cached, or nothing was dispatched)`. The time is the subprocess's alone, from the `Timing` fact the run records.

*(Source: build_unit/cli.py)*

## Expanding step sugar

**`--expand`**

Prints each named buildfile with its step sugar expanded to DS, and builds nothing.

`--expand` takes several buildfiles, and then heads each one with `# ==== <buildfile> ====`. A buildfile with no sugar prints unchanged. A step sugar error is reported as [Step sugar diagnostics](../buildfiles/sugar-diagnostics.md) states, and the exit status is 1.

*(Source: build_unit/cli.py, build_unit/expand.py)*

## Comparing two buildfiles

**`--compare-graph OLD NEW`**, **`--ignore SCHEMA,...`**

Exits 0 when two buildfiles describe the same graph, and 1 when they do not, and builds nothing.

Two buildfiles describe the same graph when their expansions hold the same facts and their dry runs plan the same commands in the same order. Each fact in one and not the other is printed as `  only in <buildfile>: <schema> <slots>`, and the first step at which the plans differ as `  the dry-run plans differ at step <n>:`. `--ignore` names schemas to leave out of the comparison, each by its name (`Glob`) or its qualified name (`scheduler.Glob`), separated by commas.

```text
  only in other.build: scheduler.Consumes product: 'other.txt' step: 'mid.txt'
build: ds.build and other.build describe different graphs
```

`--compare-graph` reads both buildfiles from the checkout, not from the committed ref a build reads ([Remote hosts and build.ini](remote.md)).

*(Source: build_unit/cli.py)*
