# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Fact-tape semantics — the WM mirror a Python harness maintains from the stream.

build-unit rebuilds working memory in Python from the engine's stream events
(`Engine.on_event`), and reads that mirror wherever it needs a fact:
`cache.key` needs each input Product's digest, the demand closure needs
Output/Consumes, the reporter needs everything.

pyds reports three fact events: `FactAssert`, `FactRetract` and `FactModify`.
A build updates facts in place: `Product{name key, pathname mutable, digest
mutable}` is re-asserted with a new digest when a step rebuilds an output, and
the mirror holds the new digest, which `cache.key` folds into the step key.

The schema reaches the engine compiled, by the `dsc` pyds bundles: a schema
reaches an engine from a compiled artefact and in no other way ([NFCT.1.1]).
"""
import pytest

pyds = pytest.importorskip("pyds")
from pyds import events                                      # noqa: E402

from build_unit.tape import Tape                             # noqa: E402

# Product, exactly as rules/scheduler.ds declares it: keyed by name, with the two
# slots a rebuild changes.
PRODUCT = """use default

schema Product scope logical:
    name:     String key
    pathname: String mutable
    digest:   String mutable
"""


def _product_engine():
    eng = pyds.Engine()
    eng.load_dsc(pyds.compile(PRODUCT, file="product.ds"))
    return eng


class Mirror:
    """A WM mirror built from the fact stream.

    `modify_aware=False` handles assert and retract only.
    """

    def __init__(self, eng, *, modify_aware: bool):
        self.eng = eng
        self.modify_aware = modify_aware
        self.live: dict[int, tuple[str, dict]] = {}
        self.kinds: list[str] = []

    def __call__(self, ev):
        match ev:
            case events.FactAssert():
                self.kinds.append("FactAssert")
                self._refresh(ev.fact_id)
            case events.FactRetract():
                self.kinds.append("FactRetract")
                self.live.pop(int(ev.fact_id), None)
            case events.FactModify():
                self.kinds.append("FactModify")
                if self.modify_aware:
                    self._refresh(ev.fact_id)
        return None

    def _refresh(self, fact_id):
        try:
            f = self.eng.facts[fact_id]
            self.live[int(fact_id)] = (f.schema, dict(f.slots))
        except KeyError:            # not live
            self.live.pop(int(fact_id), None)

    def facts(self, schema):
        return [slots for s, slots in self.live.values() if s == schema]

    def digest_of(self, name):
        for slots in self.facts("Product"):
            if slots.get("name") == name:
                return slots.get("digest")
        return None


def _engine(*, modify_aware):
    eng = _product_engine()
    mirror = Mirror(eng, modify_aware=modify_aware)
    eng.on_event = mirror
    return eng, mirror


def _rebuild_product(eng):
    """Assert a Product, then re-assert the same key with a new digest — exactly what
    the harness does when a step rebuilds an output whose bytes changed."""
    eng.assert_("Product", name="a.o", pathname="a.o", digest="OLD")
    eng.pump()
    eng.assert_("Product", name="a.o", pathname="a.o", digest="NEW")
    eng.pump()


def test_same_key_reassert_is_observable_on_the_stream():
    """A same-key re-assert reaches the stream, as a modify or as a
    retract+assert pair."""
    eng, mirror = _engine(modify_aware=True)
    _rebuild_product(eng)
    assert mirror.kinds, "no fact events at all — the stream callback saw nothing"
    # the first assert, plus at least one event for the update
    assert len(mirror.kinds) >= 2, f"update produced no event: {mirror.kinds}"


def test_modify_aware_mirror_sees_the_new_digest():
    """The mirror reports the current digest after an in-place update: the
    digest cache.key folds into the step key."""
    eng, mirror = _engine(modify_aware=True)
    _rebuild_product(eng)
    assert mirror.digest_of("a.o") == "NEW", (
        f"mirror is stale: digest={mirror.digest_of('a.o')!r}, "
        f"events={mirror.kinds}"
    )


def test_assert_retract_only_mirror_is_stale_when_the_engine_emits_modify():
    """A mirror that handles only assert and retract keeps the old digest
    when the engine signals an in-place update with `fact_modify`. Skips if
    this engine emits retract+assert instead.
    """
    eng, mirror = _engine(modify_aware=False)
    _rebuild_product(eng)
    if "FactModify" not in mirror.kinds:
        pytest.skip(f"engine did not emit FactModify (kinds={mirror.kinds}); "
                    "a naive assert/retract mirror is sufficient here")
    assert mirror.digest_of("a.o") == "OLD", (
        "expected the naive mirror to be stale after a FactModify, but it was not — "
        f"digest={mirror.digest_of('a.o')!r}, events={mirror.kinds}"
    )


def test_the_tape_sees_the_new_digest():
    """`build_unit.tape.Tape` reports the current digest after an in-place
    update, in one row."""
    eng = _product_engine()
    tape = Tape(eng).attach()
    _rebuild_product(eng)
    rows = tape["Product"].where(name="a.o")
    assert [r.digest for r in rows] == ["NEW"], rows


def test_report_observed_event_kinds(capsys):
    """Diagnostic: record what a same-key re-assert actually emits, so the
    tape's handling of it is backed by an observation rather than a reading of
    the engine's source."""
    eng, mirror = _engine(modify_aware=True)
    _rebuild_product(eng)
    with capsys.disabled():
        print(f"\n  same-key re-assert emitted: {mirror.kinds}")
        print(f"  live facts: {mirror.facts('Product')}")
