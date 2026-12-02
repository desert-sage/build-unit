<!-- SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors -->
<!-- SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later -->

# Schemas

## Schemas

Every schema the scheduler and the partner exchange declare, with its slots and the first sentence of its definition.

```{include} ../_generated/schemas.md
```

*(Source: build_unit/rules/scheduler.ds, build_unit/rules/partner.ds)*

## Who asserts each

A schema's facts come from a buildfile, from `build` itself, or from the scheduler's rules.

| Asserted by | Schemas |
|---|---|
| a buildfile | the vocabulary [The build model](../buildfiles/model.md#buildfiles) lists |
| `build` | `Graph`, `Parameter`, `Variant`, `BuildRequested`, `Product` (for a leaf), `Unsatisfiable`, `NeededStep`, `GlobMatch`, `GlobExpanded`, `Target`, `Cap`, `Requires`, `StepKey`, `KeyPart`, `Placement`, `Unplaceable`, `Cached` (from the cache index), `Dispatched`, `Materialized`, `StepResult`, `StepOutput`, `Timing`, `Ran`, `CaseFailed`, `Quiescent`, `Provenance` |
| the scheduler's rules | `Blocked`, `Ready`, `Done`, `Failed`, `Product` (for an output), `Cached` (for an output), `Cfg`, `Unmet`, `Eligible`, `Follows`, `Stalled`, `BuildOk`, `BuildFailed` |
| a partner | `ExternalStep`, `ExternalOrder`, `ExternalBefore`, `ExternalLast`, `ExternalHold`, `ExternalFail` ([The partner contract](../partners/contract.md)) |

The rules that emit each schema are [Rules and the step lifecycle](rules.md).

*(Source: build_unit/cli.py, build_unit/effects.py, build_unit/session.py, build_unit/loader.py, build_unit/rules/scheduler.ds)*
