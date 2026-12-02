# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""The fact tape — mirrors the engine's stream into queryable rows.

Driven against a real pyds engine, not a fake stream, so the tests hold the
tape to `pyds`'s event shape, handle lifetime and id semantics.
"""
import sys
from pathlib import Path

import pytest

pyds = pytest.importorskip("pyds")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit import Tape                                    # noqa: E402

SRC = """use default

schema Src scope logical:
    obj: String key
    src: String mutable

schema Consumes scope logical:
    step:    String key
    product: String key

rule expand:
    Src s
->
    emit Consumes logical step: s.obj product: s.src
"""


@pytest.fixture
def eng():
    with pyds.from_source(SRC) as e:
        yield e


def test_mirrors_asserted_facts(eng):
    tape = Tape(eng).attach()
    eng.assert_("Src", obj="a.o", src="a.c")
    eng.pump()
    assert [f.obj for f in tape["Src"]] == ["a.o"]
    assert [c.product for c in tape["Consumes"].where(step="a.o")] == ["a.c"]


def test_slots_are_attributes_and_a_mapping(eng):
    tape = Tape(eng).attach()
    eng.assert_("Src", obj="a.o", src="a.c")
    eng.pump()
    f = tape["Src"].one(obj="a.o")
    assert f.src == "a.c" and f.slots["src"] == "a.c"
    with pytest.raises(AttributeError, match="no slot 'nope'"):
        _ = f.nope


def test_where_narrows_and_one_returns_none_on_miss(eng):
    tape = Tape(eng).attach()
    eng.assert_("Src", obj="a.o", src="a.c")
    eng.assert_("Src", obj="b.o", src="b.c")
    eng.pump()
    assert len(tape["Src"]) == 2
    assert [f.obj for f in tape["Src"].where(src="b.c")] == ["b.o"]
    assert tape["Src"].one(obj="nope") is None


def test_one_refuses_an_ambiguous_match(eng):
    """`one()` asserts an identity: more than one matching row raises rather
    than returning the first."""
    tape = Tape(eng).attach()
    eng.assert_("Src", obj="a.o", src="shared")
    eng.assert_("Src", obj="b.o", src="shared")
    eng.pump()
    with pytest.raises(LookupError, match="matched 2 rows"):
        tape["Src"].one(src="shared")


def test_retract_removes_the_row(eng):
    """A same-key re-assert retract-replaces (LFAC.1.7), and the mirror
    holds the new row only."""
    tape = Tape(eng).attach()
    eng.assert_("Src", obj="a.o", src="a.c")
    eng.pump()
    eng.assert_("Src", obj="a.o", src="EDITED")      # same key -> replaces
    eng.pump()
    rows = list(tape["Src"])
    assert len(rows) == 1, rows
    assert rows[0].src == "EDITED", rows


def test_iteration_tolerates_assertion_during_the_walk(eng):
    """The drain loop reads the world and then changes it. Iterating a Relation
    while asserting must not raise."""
    tape = Tape(eng).attach()
    eng.assert_("Src", obj="a.o", src="a.c")
    eng.pump()
    for i, _f in enumerate(tape["Src"]):
        if i == 0:
            eng.assert_("Src", obj="late.o", src="late.c")
            eng.pump()
    assert len(tape["Src"]) == 2


def test_schemas_come_from_the_loaded_ruleset(eng):
    """The tape configures itself from the engine. Nothing in tape.py names
    a schema."""
    schemas = Tape(eng).attach().schemas()
    assert "Consumes" in schemas and "Src" in schemas
    # kinds come back uppercase from pyds (`STRING`), not title-case
    assert dict(schemas["Consumes"]) == {"step": "STRING", "product": "STRING"}


def test_detach_stops_mirroring(eng):
    tape = Tape(eng).attach()
    eng.assert_("Src", obj="a.o", src="a.c")
    eng.pump()
    tape.detach()
    eng.assert_("Src", obj="b.o", src="b.c")
    eng.pump()
    assert [f.obj for f in tape["Src"]] == ["a.o"]


def _scan(tape, schema, **slots):
    """What `where` must answer, by its first definition: every live row, in
    the tape's order, whose named slots all equal the given values."""
    return [f for f in tape._rows.values() if f.schema == schema
            and all(f.slots.get(k) == v for k, v in slots.items())]


def test_where_agrees_with_a_scan_through_asserts_and_replacements(eng):
    """`where` and `one` look rows up by index rather than by scanning. The
    index is kept as facts arrive, are replaced and go: every answer equals a
    scan of the tape, row for row and in order, whether the index was built
    before the changes or after them."""
    tape = Tape(eng).attach()
    for i in range(40):
        eng.assert_("Src", obj=f"{i}.o", src=f"g{i % 4}.c")
    eng.pump()
    queries = [("Src", {"src": "g1.c"}), ("Src", {"obj": "7.o"}),
               ("Src", {"obj": "7.o", "src": "g3.c"}), ("Consumes", {"step": "9.o"}),
               ("Consumes", {"product": "g2.c"}), ("Src", {"src": "nope"})]
    for schema, q in queries:                        # builds the indexes
        assert tape[schema].where(**q) == _scan(tape, schema, **q)
    for i in range(0, 40, 3):                        # same key: replaced
        eng.assert_("Src", obj=f"{i}.o", src="moved.c")
    eng.assert_("Src", obj="new.o", src="g1.c")
    eng.pump()
    for schema, q in [*queries, ("Src", {"src": "moved.c"}), ("Consumes", {"product": "moved.c"})]:
        assert tape[schema].where(**q) == _scan(tape, schema, **q), (schema, q)
    assert tape["Src"].one(obj="3.o").src == "moved.c"
    assert [f.obj for f in tape["Src"]] == [f.obj for f in _scan(tape, "Src")]
    assert len(tape["Consumes"]) == len(_scan(tape, "Consumes"))


def test_a_lookup_does_not_scan_the_whole_tape(eng):
    """A step's key digests each of its inputs with `tape["Product"].one(...)`.
    By index, thousands of lookups over tens of thousands of rows take
    milliseconds."""
    import time
    tape = Tape(eng).attach()
    n = 15000
    for i in range(n):
        eng.assert_("Src", obj=f"{i}.o", src=f"{i}.c")
    eng.pump()
    assert len(tape) == 2 * n                        # Src and Consumes
    t = time.perf_counter()
    for i in range(0, n, 5):
        assert tape["Src"].one(obj=f"{i}.o").src == f"{i}.c"
        assert len(tape["Consumes"].where(step=f"{i}.o")) == 1
    assert time.perf_counter() - t < 3.0
