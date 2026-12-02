# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Roots and the demand closure: the part of scheduling that is not rules.

A target's transitive closure is a recursive fixpoint. DS refuses a rule graph
that feeds itself ([LCYC.8.1]), and an acyclic rule graph cannot express
reachability, so the closure is a backward walk here, and the result re-enters
as facts: one `NeededStep` per step in the closure, which `ready` joins. The
walk's account is in the record: `needed_by` and `depth` say why each step is
in the build.

Only `NeededStep` decides what runs. An unneeded step does not stay `Blocked`
on its own: a sibling that consumes only leaves the requested closure hashes
unblocks with it.

Everything here is a pure function of the tape: nothing asserts, hashes or
touches a filesystem.
"""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Iterable


@dataclass(frozen=True, slots=True)
class Demand:
    """What a set of requested products needs."""

    steps: frozenset[str]
    """Every step that must run (or be reused). Asserted as `NeededStep`."""

    products: frozenset[str]
    """Every product reachable backwards from the request."""

    leaves: frozenset[str]
    """Needed products no step produces — sources and tools. The only things
    that need hashing, which is why the closure runs before any I/O."""

    needed_by: dict[str, str] = field(default_factory=dict, compare=False)
    """step → the step that consumes one of its outputs and pulled it in; "" for
    a step producing a requested root. The answer to "why is this in my
    build"."""

    depth: dict[str, int] = field(default_factory=dict, compare=False)
    """step → hops from the nearest requested root. 0 is a root's own producer.

    `compare=False` on both: a dict field would otherwise make `Demand`
    unhashable, and two demands that cover the same steps are the same
    demand."""


def roots(tape) -> frozenset[str]:
    """Products nothing consumes — what `build` with no target builds.

    `Graph` seeds expansion without demanding anything, so this is a set
    difference over the expanded graph.
    """
    produced = {o.name for o in tape["Output"]}
    consumed = ({c.product for c in tape["Consumes"]} |
                {f.product for f in tape["Follows"]})      # an order edge waits on it too
    return frozenset(produced - consumed)


def demand(tape, wanted: Iterable[str]) -> Demand:
    """Walk backwards from `wanted`: producers, their inputs, and their tools.

    A step's *tool* is an input too — the compiler is a Product of one chain and
    the `tool` of another, and the same content in two roles is one node. Miss it
    and a toolchain change does not invalidate what it built.
    """
    producer = {o.name: o.step for o in tape["Output"]}
    inputs: dict[str, set[str]] = defaultdict(set)
    for c in tape["Consumes"]:
        inputs[c.step].add(c.product)
    # A step that FOLLOWS a product waits for it as for an input, so what makes it
    # is demanded with the step -- though it is never the step's input.
    for f in tape["Follows"]:
        inputs[f.step].add(f.product)
    tools = {s.id: s.tool for s in tape["Step"] if s.slots.get("tool")}

    need_products: set[str] = set()
    need_steps: set[str] = set()
    needed_by: dict[str, str] = {}
    depth: dict[str, int] = {}
    queue: deque[tuple[str, str, int]] = deque((p, "", 0) for p in wanted)
    while queue:
        product, parent, d = queue.popleft()
        if product in need_products:
            continue
        need_products.add(product)
        step = producer.get(product)
        if step is None or step in need_steps:
            continue                       # a leaf, or a step already expanded
        need_steps.add(step)
        needed_by[step], depth[step] = parent, d
        # Sorted: `inputs` holds sets of strings, whose order varies between
        # processes under hash randomisation, and the walk records which hop
        # reached a step first, in `needed_by`, a fact in the record.
        nxt = sorted(inputs[step])
        if step in tools:
            nxt.append(tools[step])
        queue.extend((p, step, d + 1) for p in nxt)

    return Demand(
        steps=frozenset(need_steps),
        products=frozenset(need_products),
        leaves=frozenset(p for p in need_products if p not in producer),
        needed_by=needed_by,
        depth=depth,
    )
