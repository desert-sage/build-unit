# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""The verdict document.

`summarize` is tested against a hand-built tape rather than a real run: the
subject is which combinations of facts mean success, among them a build that
failed with no failing step and a seed rule's expansion request.

That the verdict comes out of the record and not the live tape is tested end to
end in test_v2_cli.py.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit.verdict import render, summarize                  # noqa: E402


class _Row:
    def __init__(self, **slots):
        self.slots = slots


class _Tape(dict):
    """Enough tape to summarise: `tape[schema]` → an iterable of rows."""

    def __missing__(self, schema):
        return []


def _tape(**by_schema):
    return _Tape({k: [_Row(**s) for s in v] for k, v in by_schema.items()})


def test_a_clean_run_is_ok():
    doc = summarize(_tape(BuildRequested=[{"root": "hello"}],
                          BuildOk=[{"root": "hello"}],
                          Dispatched=[{"step": "a.o"}],
                          Done=[{"step": "a.o"}]))
    assert doc["ok"] and doc["roots"] == ["hello"]
    assert doc["ran"] == 1 and doc["reused"] == 0


def test_a_reused_step_counts_as_reused_not_run():
    """Done without Dispatched is a cache hit."""
    doc = summarize(_tape(BuildRequested=[{"root": "hello"}],
                          BuildOk=[{"root": "hello"}],
                          Done=[{"step": "a.o"}, {"step": "hello"}],
                          Dispatched=[{"step": "hello"}]))
    assert (doc["ran"], doc["reused"]) == (1, 1)


def test_a_build_that_failed_with_no_failing_step_is_not_ok():
    """The verdict is "every requested root reached BuildOk", not "no step
    failed": a build whose input is unsatisfiable or whose graph stalls fails
    with zero failed steps."""
    doc = summarize(_tape(BuildRequested=[{"root": "hello"}],
                          Unsatisfiable=[{"name": "missing.c"}]))
    assert not doc["ok"]
    assert doc["failed_steps"] == [] and doc["unsatisfiable"] == ["missing.c"]


def test_a_stall_reaches_the_verdict():
    """A stuck build's stalled steps are in the record, and the verdict
    names them."""
    doc = summarize(_tape(BuildRequested=[{"root": "hello"}],
                          Stalled=[{"step": "hello"}]))
    assert doc["stalled"] == ["hello"] and not doc["ok"]


def test_the_legacy_expansion_seed_does_not_read_as_a_failed_root():
    """A seed rule's expansion asserts `BuildRequested{root: "__expand__"}`,
    a sentinel, not a product: it is not counted as a root."""
    doc = summarize(_tape(BuildRequested=[{"root": "hello"},
                                          {"root": "__expand__"}],
                          BuildOk=[{"root": "hello"}]))
    assert doc["ok"] and doc["roots"] == ["hello"]


def test_a_run_with_no_roots_is_not_ok():
    """A build that requested nothing is not ok."""
    assert not summarize(_tape())["ok"]


def test_failing_cases_are_named_and_sorted():
    doc = summarize(_tape(
        BuildRequested=[{"root": "gate-all.stamp"}],
        Failed=[{"step": "pyds.stamp", "exit": 1}],
        CaseFailed=[{"step": "pyds.stamp", "name": "t::b", "message": "nope"},
                    {"step": "pyds.stamp", "name": "t::a", "message": "nope"}]))
    assert [c["name"] for c in doc["cases"]] == ["t::a", "t::b"]
    assert doc["failed_steps"] == [{"step": "pyds.stamp", "exit": 1}]
    assert not doc["ok"]


def test_render_names_every_failing_case():
    """What a driver prints names every failing case."""
    doc = summarize(_tape(
        BuildRequested=[{"root": "g"}],
        CaseFailed=[{"step": "s", "name": "t::a", "message": "m"}]))
    text = "\n".join(render(doc))
    assert "FAILED" in text and "t::a" in text
