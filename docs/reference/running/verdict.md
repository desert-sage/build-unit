<!-- SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors -->
<!-- SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later -->

# Records and verdicts

## The record

**`.build/<buildfile>.<YYYYMMDD>T<HHMMSS>.<mmm>Z.buildstate`**

The account of one build: every fact the run asserted and retracted, written as the run goes.

A build opens its record before its first fact and writes each fact as it happens, so a build that dies leaves the record up to the point it died. The name carries the buildfile's name and the UTC time the run started, to the millisecond, so records of one buildfile sort by name in the order they ran. A name already taken gets `~2`, `~3`, and so on before the suffix. A record that cannot be written whole fails the build.

A dry run, `--why`, `--check` and `--leaves` leave no record.

The record names the commits the build read, as `Provenance` facts of kind `root` and attribute `ref`: subject `.` for the build root's [ref view](remote.md#the-ref-view), when there is one, and `@NAME` for each [named root](remote.md#named-roots) read at a commit.

*(Source: build_unit/record.py, build_unit/cli.py)*

## The record's header

A record carries the hash of the compiled program that produced it: the buildfile and the scheduler it is compiled with.

`--replay` exits 1 on a record whose header does not match the compiled buildfile named.

*(Source: build_unit/record.py, build_unit/cli.py)*

## Replaying a record

**`--replay RECORD`**

Reads a record into a fresh engine and prints its counters, and builds nothing.

The buildfile is compiled first, and the record is read against it. The output is one line:

```text
replay: asserts=77 facts=67 header_verified=True retracts=4 tail_bytes=0
```

The exit status is 0 when the header matched, and 1 when it did not or the record cannot be read.

*(Source: build_unit/cli.py, build_unit/record.py)*

## Importing a record

**`--import-record RECORD`**

Adds the cache entries a record holds to the build's cache index, and builds nothing.

An entry is a step key and the outputs it produced. Entries already in the index stay. The output is `build: imported <n> new key(s) from <record> (<total> total)`.

*(Source: build_unit/cli.py, build_unit/cache.py)*

## Writing a verdict

**`--verdict PATH`**

After a build, reads back the record the build wrote and writes the run's outcome to `PATH` as JSON.

The verdict is derived from the record, not from the run in memory: a record that cannot be read back is reported on stderr in place of the verdict. The verdict's lines are printed to stderr:

```text
verdict: OK (2 ran, 0 reused, 158 ms)
```

followed by `  step failed: <step> (exit <n>)`, `  stalled: <step>`, `  unsatisfiable input: <product>` and `  FAILED <case>  (<step>)` lines for each failure the record holds.

*(Source: build_unit/cli.py, build_unit/verdict.py)*

## The verdict document

The JSON object `--verdict` writes. Keys are sorted.

| Key | Value |
|---|---|
| `format` | `1` |
| `record` | The record's file name. |
| `roots` | The products requested. |
| `ok` | `true` when the record holds a `BuildOk` for every requested product. |
| `failed_steps` | Each step that failed, as `{"step": <step>, "exit": <status>}`. |
| `cases` | Each failing test case a step's `Report` named, as `{"step", "name", "message"}`. |
| `stalled` | The steps still blocked when the build stopped. |
| `unsatisfiable` | The inputs no step produces and no source provides. |
| `ran` | How many steps were dispatched. |
| `reused` | How many steps completed without being dispatched. |
| `timing` | The run's wall-clock figures in milliseconds, as strings: `wall_ms` and `compile_ms`. |

*(Source: build_unit/verdict.py, build_unit/cli.py)*
