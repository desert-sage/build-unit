<!-- SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors -->
<!-- SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later -->

# Failures and diagnostics

## Progress lines

**`  <event>[<step>] <HH:MM:SS>: <text>`**

The lines a build writes to stderr as it decides, starts and finishes each step.

| Event | Text | Said when |
|---|---|---|
| `run` | Why the step is not reused, as [Why a step runs](inspecting.md#why-a-step-runs) states the reasons. | The step is decided to run. |
| `reuse` | `key <digest> unchanged, outputs verified in place` | The step is answered from the cache index. |
| `carry` | `from <revision>: only the revision moved, and none of the <n> changed path(s) is one of its inputs or a guard` | The step is [carried](carry.md#carrying-an-output). |
| `REFUSED` | Why the step may not run. | `--protect` refuses the step ([Protecting outputs](carry.md#protecting-outputs)). |
| `queued` | `for <target>` | A remote step waits for a slot on its host. |
| `prepare` | The command, with its placeholders filled in. In place of `<step>`, the target. | An image target's [preparation](remote.md#preparing-a-target) starts. |
| `prepared` | `ok after <seconds>s`. In place of `<step>`, the target. | The preparation exited 0. |
| `PREPARE FAILED` | `exit <status> after <seconds>s`. In place of `<step>`, the target. | The preparation exited non-zero. |
| `start` | `on <target>`, or `on local` | The step's command starts. |
| `exited` | `rc <status> after <seconds>s`, or `raised` | The step's command ends. |
| `done` | `ok after <seconds>s` | The step's result is accepted. |
| `FAILED` | `exit <status> after <seconds>s`, and `, log <path>` under `--step-logs` | The step's result is a failure. |

With `--jobs` above 1, `exited` is said when a step's command ends, and `done` or `FAILED` when the build accepts its result.

*(Source: build_unit/progress.py)*

## Step output

A step's stdout and stderr are written to the build's own output as the step runs, unless `--step-logs` is given.

*(Source: build_unit/progress.py, build_unit/effects.py)*

## Steps that are never cached

**`  uncacheable[<step>]: <reason>`**

A line, written to stderr after a build's steps have run, for each step the build computed a key for that can never be answered from the cache.

`<reason>` is `effect: external — it acts on the world, which no input declares, so it is never answered from cache`, or `declares no Consumes — nothing can invalidate a cache entry, so it will not reuse one`.

*(Source: build_unit/cli.py, build_unit/effects.py)*

## Step logs

**`--step-logs DIR`**

Writes each step's stdout and stderr to a file of its own in `DIR`, in place of the build's output.

A relative `DIR` is under the build root, and is created when missing. A step's log is `<id>-<digest>.log`: the step id with each run of characters other than letters, digits, `.`, `_` and `-` replaced by `_`, cut to 80 characters, and the first eight hexadecimal digits of the SHA-256 of the id. When a step fails, its `FAILED` line names the log, and the log's last 40 lines follow it, each after `    | `:

```text
  FAILED[f.txt] 12:16:29: exit 3 after 0.0s, log /bu-tmp/w/logs/f.txt-e4723ca5.log
    | some output
    | an error
```

*(Source: build_unit/progress.py, build_unit/cli.py)*

## Why a build failed

The messages a failed build prints to stderr after its steps, each indented two spaces, in the order the failures happened.

| Message | Cause |
|---|---|
| `build step failed: <step> (exit <status>)` | A step's command failed. |
| `build failed at step <step>` | A step failed, so its requested product was not built. |
| `unsatisfiable input: no source or step produces <product>` | A product the build needs is not a source and no step outputs it. |
| `step <step> is stuck: input <product> is not produced by any step and is not a source` | The build stopped with the step waiting on that input. |
| `step <step> is stuck: it runs after <product>, which was never produced` | The build stopped with the step waiting on a product it follows. |
| `build failed: <reason>` | A [partner](../partners/contract.md) failed the build. |
| `FAILED <case>  (<step>) — <message>` | A test case the step's report names failed. |
| `<step>: exited 0 but produced no '<output>' (declared as an Output)` | A step that succeeded did not write a declared output. |
| `<step>: no target it can run on could be prepared (build.ini [docker] prepare) — <target>: exit <status>` | Every target eligible for the step failed its [preparation](remote.md#preparing-a-target). |
| `<step>: declared a '<format>' Report at <file> and did not write one` | A step that declares a report did not write it. |
| `<step>: exited 0 but its report names <n> failing case(s) — the evidence decides` | A step that succeeded wrote a report naming failing cases. |

The scheduler's rules and every message they log are [Rules and the step lifecycle](../tables/rules.md). A step that runs past [`BUILD_STEP_TIMEOUT`](environment.md#build_step_timeout) fails with exit status 1024.

*(Source: build_unit/rules/scheduler.ds, build_unit/effects.py)*

## Test reports

**`Report{step, format, output}`**

A step's declaration that one of its outputs is a test report, in the format `junit` or `pytest-json`.

After the step's command ends, `build` reads the report and asserts one `CaseFailed` fact for each failing case, named as the format names it: `<classname>::<name>` for junit. A step whose report names a failing case fails, with exit status 1, whatever its command's status. A declared report that is missing or cannot be read fails the step. Each failing case is printed as `FAILED <case>  (<step>) — <message>`, and is in the [verdict](verdict.md#the-verdict-document)'s `cases`.

*(Source: build_unit/effects.py, build_unit/report.py, build_unit/rules/scheduler.ds)*

## Partner and record failures

| Message | Cause |
|---|---|
| `build: the partner '<name>' (<entry point>) is installed but cannot be loaded: <error>` | An installed partner's entry point failed to load. Nothing runs. |
| `build: <partner> and <partner> were both asked for; a build runs beside one partner at a time` | Two partners were asked for in one run. Nothing runs. |
| `build: <reason>` | A partner refused the build before it ran. |
| `build: the record <path> is incomplete: libds's recorder could not write it whole (<error>)` | The record could not be written whole, which fails the build. |

The exit status is 1 in each case.

*(Source: build_unit/partner.py, build_unit/cli.py, build_unit/record.py)*
