# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Concurrent step execution.

`Session.drain` runs a round with a barrier: which calls are in a round is
decided by the pump, not by wall-clock, and the applies are sorted, so the
recorded fact stream is identical at any `--jobs`. The default `--jobs` is 1;
`Session.drain` says why.

`Session.run` at `--jobs > 1` does not wait for a round: a step's result
applies when it finishes and what it unblocks starts at once. Under any
completion order a build makes the same Products with the same digests and
reaches the same verdicts; the record's bytes are not asserted. Those tests are
at the bottom.
"""
import sys
import threading
import time
from pathlib import Path

import pytest

pyds = pytest.importorskip("pyds")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit import Session                                    # noqa: E402
from build_unit.handlers import Registry                          # noqa: E402
from build_unit.session import Deferred                           # noqa: E402

SRC = """use default

service slow.thing:
    "A slow effect."
    kwarg step: String
    no response

schema Tick scope logical:
    step: String key

schema Note scope logical:
    step: String key
    body: String mutable
"""


def _session(jobs, handler):
    eng = pyds.from_source(SRC)
    reg = Registry()
    reg.handler("slow.thing")(handler)
    return Session(eng, reg, jobs=jobs).attach()


def _queue(session, *steps):
    """Put calls straight on the session's queue, as a pump would."""
    for s in steps:
        session._calls.append({"service": "slow.thing", "args": {"step": s}})


# ── the barrier and the ordering guarantee ──────────────────────────────────

def _sleepy(order):
    """A handler whose work sleeps longer for alphabetically earlier steps,
    so completion order is the reverse of key order.
    """
    delays = {"a": 0.09, "b": 0.05, "c": 0.01}

    def handler(session, step):
        def work():
            time.sleep(delays.get(step, 0.0))
            return step

        def apply(result):
            order.append(result)
            session.engine.assert_("Tick", step=result)
        return Deferred(key=step, work=work, apply=apply)
    return handler


def test_results_apply_in_key_order_not_completion_order():
    """The fact stream is emitted canonically however the subprocesses raced."""
    order = []
    s = _session(4, _sleepy(order))
    try:
        _queue(s, "a", "b", "c")
        assert s.drain() == 3
        assert order == ["a", "b", "c"], order
    finally:
        s.close()


def test_the_same_stream_comes_out_at_every_width():
    """Serial and parallel runs of the same round produce identical facts
    in identical order."""
    got = []
    for jobs in (1, 2, 8):
        order = []
        s = _session(jobs, _sleepy(order))
        try:
            _queue(s, "a", "b", "c")
            s.drain()
            got.append(tuple(order))
        finally:
            s.close()
    assert len(set(got)) == 1, got


def test_the_work_really_does_overlap():
    """Steps run concurrently. Three 300ms sleeps take ~900ms in sequence
    and ~300ms concurrently; the bound sits halfway, 300ms from each."""
    def handler(session, step):
        return Deferred(key=step, work=lambda: time.sleep(0.3),
                        apply=lambda r: None)
    s = _session(4, handler)
    try:
        _queue(s, "a", "b", "c")
        began = time.monotonic()
        s.drain()
        elapsed = time.monotonic() - began
    finally:
        s.close()
    assert elapsed < 0.6, f"{elapsed:.3f}s — the work did not overlap"


def test_serial_really_is_serial():
    """Under `--serial` no two steps are in flight together."""
    live, peak = [0], [0]
    lock = threading.Lock()

    def handler(session, step):
        def work():
            with lock:
                live[0] += 1
                peak[0] = max(peak[0], live[0])
            time.sleep(0.02)
            with lock:
                live[0] -= 1
        return Deferred(key=step, work=work, apply=lambda r: None)

    s = _session(1, handler)
    try:
        _queue(s, "a", "b", "c")
        s.drain()
    finally:
        s.close()
    assert peak[0] == 1, f"{peak[0]} steps were in flight under --serial"


# ── a worker that dies ──────────────────────────────────────────────────────

def test_a_worker_that_raises_does_not_take_its_siblings_with_it():
    """A worker that raises hands its exception to its own step's apply;
    every other step in the round is applied with its result."""
    applied = {}

    def handler(session, step):
        def work():
            if step == "b":
                raise RuntimeError("the subprocess exploded")
            return step
        return Deferred(key=step, work=work,
                        apply=lambda r: applied.__setitem__(step, r))

    s = _session(4, handler)
    try:
        _queue(s, "a", "b", "c")
        assert s.drain() == 3
    finally:
        s.close()
    assert applied["a"] == "a" and applied["c"] == "c"
    assert isinstance(applied["b"], RuntimeError)


def test_a_handler_that_asserts_directly_still_works():
    """A handler that asserts directly and returns None works without the
    deferred protocol."""
    def handler(session, step):
        session.engine.assert_("Tick", step=step)

    s = _session(4, handler)
    try:
        _queue(s, "a", "b")
        assert s.drain() == 2
        assert sorted(t.slots["step"] for t in s.tape["Tick"]) == ["a", "b"]
    finally:
        s.close()


# ── pipelined completion: a build's loop at --jobs > 1 ─────────────────

def _graph(steps):
    """A buildfile of (id, argv, consumes) steps, each making `<id>.out`."""
    lines = ["import scheduler", "", "rule graph:", "    Graph", "->"]
    for sid, argv, consumes in steps:
        lines.append(f'    emit Step     logical id: "{sid}" tool: "sh" argv: "{argv}"')
        lines.append(f'    emit Output   logical name: "{sid}.out" step: "{sid}" '
                     f'pathname: "{sid}.out"')
        for c in consumes:
            lines.append(f'    emit Consumes logical step: "{sid}" product: "{c}"')
    return "\n".join(lines) + "\n"


def _sh(script: str) -> str:
    """`sh -c "<script>"` as a DS string literal's contents."""
    return 'sh -c \\"' + script + '\\"'


def test_a_long_step_does_not_hold_up_a_chain_beside_it(tmp_path):
    """A build's steps run with no barrier: `a -> b -> c` beside a 1.5 s
    step finishes while the long step is still running.

    Read from the steps' own clocks, not from the build's wall time: each writes
    when it ended, and the chain's last step ends before the long one."""
    (tmp_path / "seed.txt").write_text("seed\n")
    stamp = "date +%s.%N > {{outputs}}"
    (tmp_path / "demo.build").write_text(_graph([
        ("slow", _sh(f"sleep 1.5; {stamp}"), ["seed.txt"]),
        ("a",    _sh(f"sleep 0.1; {stamp}"), ["seed.txt"]),
        ("b",    _sh(f"sleep 0.1; {stamp}"), ["a.out"]),
        ("c",    _sh(f"sleep 0.1; {stamp}"), ["b.out"]),
    ]))
    from build_unit.cli import main
    assert main(["--root", str(tmp_path), "--jobs", "4",
                 "slow.out", "c.out"]) == 0
    ended = {s: float((tmp_path / f"{s}.out").read_text()) for s in "abc"}
    slow = float((tmp_path / "slow.out").read_text())
    assert ended["a"] < ended["b"] < ended["c"] < slow, (ended, slow)


def _outcome(root):
    """What pipelining guarantees across completion orders: every output's bytes, and
    the verdict's failures."""
    import hashlib
    import json
    digests = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
               for p in sorted(root.glob("*.out"))}
    doc = json.loads((root / "v.json").read_text())
    return digests, sorted((f["step"], f["exit"]) for f in doc["failed_steps"])


@pytest.mark.parametrize("seed", [0, 1, 2])
def test_any_completion_order_gives_the_same_outcome(tmp_path, seed):
    """The same graph with its steps' delays shuffled, so they finish in a
    different order every run, makes the same outputs with the same bytes, and
    fails the same step the same way, as the same graph run one step at a time.
    A failing step and one that depends on it are in it, so the verdict is part
    of what is compared."""
    import random
    rng = random.Random(seed)
    fan = [f"f{i}" for i in range(6)]

    def graph(delay):
        steps = [(f, _sh(f"sleep {delay(f)}; echo {f} > {{{{outputs}}}}"), ["seed.txt"])
                 for f in fan]
        steps.append(("join", _sh("cat " + " ".join(f"{f}.out" for f in fan)
                                  + " > {{outputs}}"), [f"{f}.out" for f in fan]))
        steps.append(("bad", _sh(f"sleep {delay('bad')}; exit 4"), ["f0.out"]))
        steps.append(("after", _sh("echo after > {{outputs}}"), ["bad.out"]))
        return _graph(steps)

    from build_unit.cli import main
    got = []
    for jobs, delay in ((["--serial"], lambda s: 0),
                        (["--jobs", "6"], lambda s: round(rng.uniform(0, 0.3), 2))):
        root = tmp_path / ("serial" if jobs == ["--serial"] else "wide")
        root.mkdir()
        (root / "seed.txt").write_text("seed\n")
        (root / "demo.build").write_text(graph(delay))
        rc = main(["--root", str(root), "--verdict", str(root / "v.json"),
                   *jobs, "join.out", "after.out"])
        assert rc == 1, "the build with a failing step passed"
        got.append(_outcome(root))
    assert got[0] == got[1], got
    digests, failed = got[0]
    assert set(digests) == {f"{f}.out" for f in fan} | {"join.out"}, digests
    assert failed == [("bad", 4)], failed
