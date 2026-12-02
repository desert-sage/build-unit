<!-- SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors -->
<!-- SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later -->

# Parameters and variants

## Parameters

**`-D NAME=VALUE`**

Sets the build parameter `NAME` to `VALUE`.

Each `-D` asserts one `Parameter` fact, `name: NAME`, `val: VALUE`, before the graph is expanded, and a buildfile reads it as it reads any fact. `-D` is repeatable, and a name given twice takes its last value. Every parameter given enters the [variant tag](#the-variant-tag), whether or not the graph reads it.

*(Source: build_unit/cli.py, build_unit/rules/scheduler.ds)*

## Defaults

**`ParamDefault{name, val, prefix, suffix}`**, **`Cfg{name, val}`**

A parameter with a fallback: the buildfile declares a `ParamDefault`, and the scheduler resolves it to a `Cfg` a recipe reads.

With a `Parameter` of the same name, the `Cfg`'s value is `prefix`, the parameter's value and `suffix`, joined. Without one, the `Cfg`'s value is `val`, and `prefix` and `suffix` are not used. A recipe reads `Cfg`, not `Parameter`. The step sugar form is [`param`](../buildfiles/sugar.md).

*(Source: build_unit/rules/scheduler.ds)*

## The variant tag

**`Variant{id: "variant", tag}`**

A short digest of the build's parameters, empty for a build with no `-D`.

The tag is the first twelve hexadecimal digits of the SHA-256 of each `NAME=VALUE` followed by a NUL byte, in name order. The build asserts it as a `Variant` fact, and it enters every step key.

*(Source: build_unit/effects.py, build_unit/cli.py)*

## Isolated graphs

**`Isolated{id: "graph"}`**

A graph's declaration that its recipes address their outputs through `{outputs}` and their tool through `{tool}`, so a build with a non-empty tag can write its outputs to an overlay.

In a graph that declares `Isolated`, a build with a non-empty variant tag writes every declared output under `.build/var/<tag>/`, at its declared pathname, and resolves every leaf there first, then in the build's source tree. A graph that does not declare it writes its outputs at their declared pathnames whatever the tag. The step sugar form is [`graph isolated`](../buildfiles/sugar.md). The tokens are [The build model](../buildfiles/model.md).

*(Source: build_unit/effects.py, build_unit/cli.py, build_unit/rules/scheduler.ds)*

## Outputs outside the build root

A variant build of an `Isolated` graph refuses a step in the targets' closure whose declared output pathname contains `..`, and runs nothing.

```text
build: this configuration cannot be isolated — these outputs climb out of the build root, so two variants would collide on one file: up.txt
```

The exit status is 1. A step outside the closure is not checked.

*(Source: build_unit/cli.py, build_unit/effects.py)*
