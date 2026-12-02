<!-- SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors -->
<!-- SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later -->

# Rules and the step lifecycle

## The step lifecycle

A step in the build's closure is `Blocked` while its tool or an input is not a product, `Ready` once neither is and it is neither `Done` nor `Failed`, and then keyed. A key the cache answers makes the step's outputs products and the step `Done`. Any other key runs the step: exit status 0 makes it `Done` and its outputs products, and any other status makes it `Failed`. A requested product that becomes a product is `BuildOk`, and a failed step fails every requested product.

*(Source: build_unit/rules/scheduler.ds)*

## Rule order

The scheduler's rules fire in the order they are written: a rule earlier in the table takes precedence over a later one.

*(Source: build_unit/rules/scheduler.ds)*

## Rules

Every rule of the scheduler, in order, with its definition, what it emits, publishes or calls, and what it logs.

```{include} ../_generated/rules.md
```

The messages are explained in [Why a build failed](../running/diagnostics.md#why-a-build-failed).

*(Source: build_unit/rules/scheduler.ds)*
