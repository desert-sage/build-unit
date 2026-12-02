<!-- SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors -->
<!-- SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later -->

# Concurrency

## Concurrent graphs

**`Concurrent{id: "graph"}`**

A graph's declaration that its steps may run at the same time: no two of them write the same file, and none relies on a side effect in the working tree another step also touches.

The step sugar form is [`graph concurrent`](../buildfiles/sugar.md).

*(Source: build_unit/rules/scheduler.ds)*

## Width

**`--jobs N`**, **`--serial`**

The number of steps a build runs at once.

| Given | Width |
|---|---|
| neither | 1, or 4 for a graph that declares `Concurrent` |
| `--jobs N` | `N`, at least 1, whatever the graph declares |
| `--serial` | 1, and the closure's leaves are hashed one at a time |

The width is set once the graph is expanded, before any step is dispatched.

*(Source: build_unit/cli.py)*

## Hashing the leaves

A build hashes the leaves of the targets' closure concurrently, one worker per CPU, at any width but `--serial`.

The products are asserted in the same order at any number of workers.

*(Source: build_unit/cli.py)*

## Local slots

When a build runs its local steps in slot clones, it keeps one slot per step it may run at once.

Two steps running at the same time never share a slot's tree. When a build uses slot clones is [Remote hosts and build.ini](remote.md).

*(Source: build_unit/cli.py, build_unit/slots.py)*
