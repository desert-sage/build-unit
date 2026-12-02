<!-- SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors -->
<!-- SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later -->

# Running a build

## Synopsis

**`build [OPTION]... [TARGET]...`**

Builds products from the graph one buildfile describes.

Options and targets appear in any order. Each [option](flags.md) is documented on the page the option table names.

*(Source: build_unit/cli.py)*

## Targets

**`TARGET`**

A buildfile to build from, or the name of a product to build.

A `TARGET` naming a file under the build root whose name ends `.build` is a buildfile, and so is `@NAME/<path>.build`, a buildfile in a [named root](remote.md#named-roots): it is compiled as `@NAME/<path>.build`, its imports resolve against the build root and `-L`, and its products and outputs are the build root's. Every other `TARGET` is a product name. With no buildfile named, the buildfile is the one `.build` file in the build root. With no product named, the build builds every root: every product a step outputs and no step consumes or follows. A product name that no step produces and that is not a source fails the build as an unsatisfiable input.

*(Source: build_unit/cli.py, build_unit/loader.py, build_unit/closure.py)*

## One buildfile per run

A run compiles exactly one buildfile.

| Condition | Message | Exit |
|---|---|---|
| No buildfile named, and none in the build root | `build: no build file in <root>` | 1 |
| More than one buildfile named, or none named and several in the build root | `` build: <n> build files; multi-file graphs are not implemented yet — name one explicitly `` | 1 |
| The graph has no root and no product is named | `build: no root product (nothing is built)` | 1 |

*(Source: build_unit/cli.py)*

## The build root

**`--root DIR`**

The directory a build runs in. The default is the current directory.

Targets are resolved against the build root, the buildfile is looked for in it, and the build's state is kept under it in `.build/` ([Build state on disk](state.md)). Where a build reads its sources from depends on `build.ini` ([Remote hosts and build.ini](remote.md)).

*(Source: build_unit/cli.py)*

## Import search path

**`-L DIR`**

Adds `DIR` to the directories an import in the buildfile is resolved in.

The directories are searched in order: the directory the buildfile is read from, the directory holding the scheduler's rules, then each `-L DIR` in the order given. `-L` is repeatable. DS imports are [Imports](inv:author:std:doc#lang/imports).

*(Source: build_unit/cli.py)*

## Parameters

**`-D NAME=VALUE`**

Sets a build parameter, as [Parameters and variants](variants.md) states.

*(Source: build_unit/cli.py)*

## Exit status

| Status | Meaning |
|---|---|
| 0 | Every requested product was built, or the option run in place of a build succeeded. |
| 1 | The build failed, or `build` refused to start it. |
| 2 | The command line did not parse. `build` prints its usage and the error to stderr. |

*(Source: build_unit/cli.py)*

## The last line

**`build: OK (<products>) in <ms> ms`**, **`build: FAILED (<products>) in <ms> ms`**

The line a build ends with, naming the products requested and the wall-clock time of the run.

`build: OK` is written to stdout and `build: FAILED` to stderr. A build is OK when every requested product was built and no rule concluded the build failed. The messages that say why a build failed precede the line ([Failures and diagnostics](diagnostics.md)).

*(Source: build_unit/cli.py)*

## A buildfile that does not compile

**`build: <buildfile> did not compile:`**

The report of a buildfile the DS compiler refuses, followed by the compiler's diagnostics. The exit status is 1.

The compiler compiles the program `build` writes: the `use` line, the scheduler import, and the buildfile's declarations with its step sugar expanded. A diagnostic's `File` line names a line of that program, so a line follows each diagnostic naming the line of the buildfile it is on:

| Line | Said when |
|---|---|
| `at <buildfile>:<line>` | The diagnostic is in DS the buildfile wrote. |
| `from <buildfile>:<line>: <sugar>` | The diagnostic is in what a step sugar block expands to. `<sugar>` is the line of the block it came from: an `each` or `with` line for its `where`, else the line that made it. |
| `in the header the loader adds: ...` | The diagnostic is in the `use` line or the scheduler import. |

```text
build: bad.build did not compile:

File "bad.build", line 6, column 10
        emit Nope logical x: "1"
             ^
DS_VALIDATE_UNKNOWN_SCHEMA: `emit Nope`: unknown schema `Nope` ([LGRA.22.4])
  hint: declare it in this file, or bring it into scope with `from <lib> import Nope`
  at bad.build:4
```

```text
build: each.build did not compile:

File "each.build", line 6, column 20
        Test t where t.nope == "x"
                       ^
DS_VALIDATE_UNKNOWN_SLOT: schema `Test` has no slot `nope`
  from each.build:4: each Test t where t.nope == "x"
```

In a buildfile with step sugar, DS that does not parse is reported before the compiler runs, at its own line in the buildfile:

```text
build: ds.build did not compile:

File "ds.build", line 7, column 5
DS_PARSE_GENERIC: expected a schema name, found end of line
        emit
        ^
```

The compiler's diagnostics are [Diagnostics](inv:author:std:doc#tools/diagnostics). A step sugar error is reported before the compiler runs ([Step sugar diagnostics](../buildfiles/sugar-diagnostics.md)).

*(Source: build_unit/cli.py, build_unit/loader.py, build_unit/expand.py)*
