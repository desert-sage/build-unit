# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""The session + handler registry — the effect-handler cycle.

Driven against the real engine and a miniature ruleset, not `scheduler.ds`:
the subject is the cycle itself (call, capture, handle, assert, re-pump), not
the build scheduler, which has its own suite.
"""
import sys
from pathlib import Path

import pytest

pyds = pytest.importorskip("pyds")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit import EffectError, Registry, Session, Stalled   # noqa: E402

# One effect, one rule that performs it, one fact that proves the answer came
# back. `Quiescent` exists because Session.quiesce() asserts it unconditionally.
SRC = """use default

service work.do:
    "Do the work for `item`; assert Done{item}."
    kwarg item: String
    no response

schema Todo scope logical:
    item: String key

schema Done scope logical:
    item: String key

schema Quiescent scope logical:
    id: String key

rule finished:
    Done d
->
    log info "done {d.item}"

rule dispatch:
    Todo t
    no Done d where d.item == t.item
->
    call work.do item: t.item nocooldown
"""


def _session(*, handled=None):
    reg = Registry()

    @reg.handler("work.do")
    def work_do(session, item):
        (handled if handled is not None else []).append(item)
        session.engine.assert_("Done", item=item)

    eng = pyds.from_source(SRC)
    return Session(eng, reg).attach()


def test_the_cycle_completes_and_the_answer_re_enters_as_a_fact():
    handled: list[str] = []
    with _session(handled=handled) as s:
        s.engine.assert_("Todo", item="a")
        s.run()
        assert handled == ["a"]
        assert [f.item for f in s.tape["Done"]] == ["a"]


def test_handlers_receive_the_call_kwargs_as_keywords():
    """A handler's signature is its effect's signature, so a mismatch is a
    TypeError naming both sides."""
    reg = Registry()

    @reg.handler("work.do")
    def wrong_signature(session, wrong_name):   # noqa: ARG001
        pass

    with pyds.from_source(SRC) as eng:
        s = Session(eng, reg).attach()
        s.engine.assert_("Todo", item="a")
        with pytest.raises(TypeError, match="item"):
            s.run()


def test_quiescence_is_asserted_so_the_rules_can_diagnose():
    """The loop states what only it knows as a fact, and leaves its meaning
    to the rules."""
    with _session() as s:
        s.engine.assert_("Todo", item="a")
        s.run()
        assert [f.id for f in s.tape["Quiescent"]] == ["quiescent"]


def test_rule_logs_are_captured_not_printed():
    """`log` events are kept, so a reporter can render diagnostics from what
    the rules emitted."""
    with _session() as s:
        s.engine.assert_("Todo", item="a")
        s.run()
        assert any("done a" in str(e.get("message", "")) for e in s.logs), s.logs


def test_a_handler_that_does_nothing_quiesces_rather_than_spins():
    """A no-op handler leaves the rule's negation unsatisfied, and the loop
    still terminates: rete does not re-fire an activation when nothing
    changed. The build ends quiescent with the work undone, a stall for the
    rules to diagnose.
    """
    reg = Registry()
    calls: list[str] = []

    @reg.handler("work.do")
    def never_finishes(session, item):          # noqa: ARG001
        calls.append(item)

    with pyds.from_source(SRC) as eng:
        s = Session(eng, reg).attach()
        s.engine.assert_("Todo", item="a")
        s.run(max_rounds=50)
        assert calls == ["a"], calls          # asked once, not once per round
        assert not list(s.tape["Done"])


def test_a_genuinely_looping_graph_fails_loudly():
    """max_rounds stops a run whose rules never run out of activations: this
    handler creates new work on every call."""
    reg = Registry()

    @reg.handler("work.do")
    def spawns_more(session, item):
        session.engine.assert_("Todo", item=item + "x")

    with pyds.from_source(SRC) as eng:
        s = Session(eng, reg).attach()
        s.engine.assert_("Todo", item="a")
        with pytest.raises(Stalled, match="looping"):
            s.run(max_rounds=5)


# ── the registry is checked against the ruleset ─────────────────────────────

def test_verify_accepts_a_matching_surface():
    reg = Registry()
    reg.handler("work.do")(lambda session, item: None)
    reg.verify(["work.do"])


def test_verify_rejects_a_handler_with_no_declaration():
    """A handler bound to an effect the ruleset does not declare is
    refused."""
    reg = Registry()
    reg.handler("work.do")(lambda session, item: None)
    reg.handler("secret.side_effect")(lambda session: None)
    with pytest.raises(EffectError, match="no `service` declaration"):
        reg.verify(["work.do"])


def test_verify_rejects_a_declaration_with_no_handler():
    """A service the rules call with no handler bound is refused at load,
    not left to stall the build."""
    reg = Registry()
    reg.handler("work.do")(lambda session, item: None)
    with pytest.raises(EffectError, match="wait forever"):
        reg.verify(["work.do", "exec.run"])


def test_an_effect_has_exactly_one_handler():
    reg = Registry()
    reg.handler("work.do")(lambda session, item: None)
    with pytest.raises(EffectError, match="already has a handler"):
        reg.handler("work.do")(lambda session, item: None)


def test_dispatching_an_unregistered_service_is_an_error():
    """Dispatching a service with no handler raises; verify() refuses such a
    ruleset at load."""
    reg = Registry()
    with pytest.raises(EffectError, match="no handler for"):
        reg.dispatch(None, "work.do", {"item": "a"})
