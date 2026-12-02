# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Roots and the demand closure.

Driven through a real engine, so the graph under test is the one the rules
produced.
"""
import sys
from pathlib import Path

import pytest

pyds = pytest.importorskip("pyds")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit import Tape                                     # noqa: E402
from build_unit.closure import demand, roots                    # noqa: E402

# Two independent chains sharing every leaf. `prog` needs a.o; `other` needs
# nothing but the shared tool and source.
SRC = """use default

schema Seed scope logical:
    id: String key

schema Step scope logical:
    id:   String key
    tool: String mutable
    argv: String mutable

schema Output scope logical:
    name:     String key
    step:     String mutable
    pathname: String mutable

schema Consumes scope logical:
    step:    String key
    product: String key

rule graph:
    Seed
->
    emit Step     logical id: "a.o" tool: "cc" argv: "cc -c a.c"
    emit Output   logical name: "a.o" step: "a.o" pathname: "a.o"
    emit Consumes logical step: "a.o" product: "a.c"

    emit Step     logical id: "prog" tool: "cc" argv: "cc -o prog a.o"
    emit Output   logical name: "prog" step: "prog" pathname: "prog"
    emit Consumes logical step: "prog" product: "a.o"

    emit Step     logical id: "other" tool: "cc" argv: "cc -c other.c"
    emit Output   logical name: "other" step: "other" pathname: "other"
    emit Consumes logical step: "other" product: "a.c"
"""


@pytest.fixture
def tape():
    with pyds.from_source(SRC) as eng:
        t = Tape(eng).attach()
        eng.assert_("Seed", id="go")
        eng.pump()
        yield t


def test_roots_are_products_nothing_consumes(tape):
    """With Graph seeding expansion, the roots are a set difference."""
    assert roots(tape) == {"prog", "other"}


def test_the_closure_stops_at_what_was_asked_for(tape):
    """A step that shares its leaves (`a.c`, `cc`) with its siblings does not
    pull the siblings in: one requested product dispatches only its own
    closure."""
    d = demand(tape, ["prog"])
    assert d.steps == {"prog", "a.o"}, d.steps
    assert "other" not in d.steps


def test_the_tool_is_an_input(tape):
    """The compiler is a Product of one chain and the `tool` of another. Miss it
    and a toolchain change does not invalidate what it built."""
    d = demand(tape, ["prog"])
    assert "cc" in d.products and "cc" in d.leaves


def test_leaves_are_what_needs_hashing(tape):
    """Leaves are sources and tools only: the closure runs before any I/O,
    so the hashing set is known first."""
    d = demand(tape, ["prog"])
    assert d.leaves == {"a.c", "cc"}, d.leaves
    assert "a.o" not in d.leaves       # produced, so hashed after it is built


def test_requesting_everything_reaches_everything(tape):
    d = demand(tape, roots(tape))
    assert d.steps == {"prog", "a.o", "other"}


def test_an_unknown_target_yields_only_itself(tape):
    """An unknown target resolves to a leaf that no step produces, which the
    caller reports as unsatisfiable; it does not build the whole graph."""
    d = demand(tape, ["nope"])
    assert d.steps == frozenset()
    assert d.leaves == {"nope"}


# ── the walk's account of itself ──────────────────────────────────
#
# The walk records which step pulled each one in, and how far from the request.

def test_the_closure_says_why_each_step_is_in_the_build(tape):
    """Each step in the closure names the step that pulled it in, and its
    depth from the request."""
    d = demand(tape, ["prog"])
    assert d.needed_by == {"prog": "", "a.o": "prog"}, d.needed_by
    assert d.depth == {"prog": 0, "a.o": 1}, d.depth


def test_a_step_producing_a_requested_root_is_attributed_to_the_request(tape):
    """A step producing a requested root is attributed to `""`: nothing
    pulled it in. A step whose attribution was never recorded is absent from
    the mapping."""
    d = demand(tape, ["prog"])
    assert d.needed_by["prog"] == ""
    assert "other" not in d.needed_by      # outside the closure: no entry at all


# Two consumers of one shared object — the shape that makes traversal order
# observable. `a.o` and `b.o` both consume `shared.o`, so whichever is expanded
# first is the one `shared` gets attributed to.
SHARED = """use default

schema Seed scope logical:
    id: String key

schema Step scope logical:
    id:   String key
    tool: String mutable
    argv: String mutable

schema Output scope logical:
    name:     String key
    step:     String mutable
    pathname: String mutable

schema Consumes scope logical:
    step:    String key
    product: String key

rule graph:
    Seed
->
    emit Step     logical id: "shared.o" tool: "cc" argv: "cc -c shared.c"
    emit Output   logical name: "shared.o" step: "shared.o" pathname: "shared.o"
    emit Consumes logical step: "shared.o" product: "shared.c"

    emit Step     logical id: "a.o" tool: "cc" argv: "cc -c a.c"
    emit Output   logical name: "a.o" step: "a.o" pathname: "a.o"
    emit Consumes logical step: "a.o" product: "shared.o"

    emit Step     logical id: "b.o" tool: "cc" argv: "cc -c b.c"
    emit Output   logical name: "b.o" step: "b.o" pathname: "b.o"
    emit Consumes logical step: "b.o" product: "shared.o"

    emit Step     logical id: "prog" tool: "cc" argv: "cc -o prog a.o b.o"
    emit Output   logical name: "prog" step: "prog" pathname: "prog"
    emit Consumes logical step: "prog" product: "a.o"
    emit Consumes logical step: "prog" product: "b.o"
"""


def test_attribution_does_not_depend_on_the_hash_seed():
    """The walk visits a step's inputs in sorted order, so which hop arrives
    first, which the record holds, is the same on every run.

    A step's inputs are a `set` of strings, whose iteration order varies with
    PYTHONHASHSEED. `shared.o` is consumed by both `a.o` and `b.o`; sorted,
    `a.o` always wins. An unsorted walk fails here in about half of all
    interpreter starts.
    """
    with pyds.from_source(SHARED) as eng:
        t = Tape(eng).attach()
        eng.assert_("Seed", id="go")
        eng.pump()
        d = demand(t, ["prog"])
        assert d.steps == {"prog", "a.o", "b.o", "shared.o"}
        assert d.needed_by["shared.o"] == "a.o", d.needed_by
        assert d.depth == {"prog": 0, "a.o": 1, "b.o": 1, "shared.o": 2}, d.depth


def test_a_diamond_visits_each_step_once(tape):
    """A shared dependency is expanded once."""
    with pyds.from_source(SRC.replace(
            'emit Consumes logical step: "other" product: "a.c"',
            'emit Consumes logical step: "other" product: "a.o"')) as eng:
        t = Tape(eng).attach()
        eng.assert_("Seed", id="go")
        eng.pump()
        d = demand(t, ["prog", "other"])
        assert d.steps == {"prog", "other", "a.o"}
        assert d.leaves == {"a.c", "cc"}
