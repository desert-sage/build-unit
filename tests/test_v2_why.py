# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""`--check`'s graph query — the guard half of `--why`.

Pure: `uncacheable()` needs no keys, no hashing and no demand closure, so
`--check` runs over the whole graph once it expands. The verdict lines that
need real step keys are tested end to end in test_v2_cli.py, against a real
tree.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit.why import check, uncacheable                     # noqa: E402


class _Row:
    def __init__(self, **slots):
        self.slots = slots


class _Rel(list):
    def where(self, **slots):
        return [r for r in self
                if all(r.slots.get(k) == v for k, v in slots.items())]

    def one(self, **slots):
        found = self.where(**slots)
        return found[0] if found else None


class _Tape(dict):
    def __missing__(self, schema):
        return _Rel()


def _tape(steps, consumes=()):
    """steps: [(id, effect)]; consumes: [(step, product)]."""
    return _Tape({
        "Step": _Rel(_Row(id=i, effect=e) for i, e in steps),
        "Consumes": _Rel(_Row(step=s, product=p) for s, p in consumes),
    })


def test_a_step_that_declares_nothing_is_named():
    """A step that declares no Consumes is never answered from cache, and
    `--check` names it."""
    assert uncacheable(_tape([("render", ""), ("hello.o", "")],
                             [("hello.o", "hello.c")])) == ["render"]


def test_an_external_step_is_exempt_and_that_is_a_decision():
    """An `effect: "external"` step declares its result is not a function
    of its inputs, and `--check` does not name it."""
    assert uncacheable(_tape([("flash.stamp", "external")])) == []


def test_check_passes_when_every_step_declares_its_inputs():
    rc, lines = check(_tape([("hello.o", "")], [("hello.o", "hello.c")]))
    assert rc == 0 and "OK" in lines[0]


def test_check_fails_and_names_them():
    """`--check` and the diagnostic are the same code; only the exit status
    differs, and each names the steps."""
    rc, lines = check(_tape([("a", ""), ("b", ""), ("c", "")], [("c", "x")]))
    assert rc == 1
    assert [l.strip() for l in lines if l.startswith("  ")] == ["a", "b"]
    assert "2 of 3" in lines[0]


def test_check_on_an_empty_graph_passes_rather_than_dividing_by_zero():
    rc, _ = check(_tape([]))
    assert rc == 0
