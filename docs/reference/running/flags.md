<!-- SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors -->
<!-- SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later -->

# Command-line options

## Options

Every option `build` accepts, with its argument, its default and its help text.

```{include} ../_generated/flags.md
```

*(Source: build_unit/cli.py)*

## Where each option is documented

| Option | Page |
|---|---|
| `TARGET`, `--root`, `-L`, `-D` | [Running a build](invoking.md) |
| `--dry-run`, `--why`, `--check`, `--leaves`, `--profile`, `--expand`, `--compare-graph`, `--ignore` | [Inspecting a graph](inspecting.md) |
| `--verdict`, `--replay`, `--import-record` | [Records and verdicts](verdict.md) |
| `-D` | [Parameters and variants](variants.md) |
| `--jobs`, `--serial` | [Concurrency](concurrency.md) |
| `--revision`, `--carry-guard`, `--no-carry`, `--protect` | [Carry and protect](carry.md) |
| `--run-id` | [Remote hosts and build.ini](remote.md) |
| `--step-logs` | [Failures and diagnostics](diagnostics.md) |

## Partner options

An installed partner adds its own options to `build` ([The partner contract](../partners/contract.md)). With no partner installed, `build` has none.

*(Source: build_unit/cli.py, build_unit/partner.py)*
