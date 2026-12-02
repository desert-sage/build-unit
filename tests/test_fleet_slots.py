# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Per-host slots and dispatch by free slot.

`[slots]` in build.ini says how many steps each HOST (ssh alias) may run at
once; an alias it does not name has 1. A ready remote step is placed when a
worker is ready to run it — at its home host if that host has a free slot,
otherwise on the eligible host with the most free slots, otherwise it waits.

The placement test is here (slots 4/2/1, a synthetic ready set, no host over
its slots, a long step on one architecture not holding up another), against
`placement.SlotTable` directly and again through `exec.run` with ssh and scp
faked, so the remote path's own use of the table is what is measured.
"""
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit import placement, remote                          # noqa: E402


# ── [slots] ──────────────────────────────────────────────────────────────────

def _cp(text: str):
    import configparser
    cp = configparser.ConfigParser(interpolation=None)
    cp.read_string(text)
    return cp


def test_no_slots_section_is_one_slot_everywhere():
    assert remote.host_slots(_cp("[hosts]\nhost-arm64-darwin = /x\n")) == {}
    table = placement.SlotTable(remote.host_slots(_cp("")))
    assert table.size("host-arm64-darwin") == 1


def test_slots_are_read_per_alias():
    got = remote.host_slots(_cp("[slots]\nhost-amd64-linux = 4\nhost-arm64-linux = 2\n"))
    assert got == {"host-amd64-linux": 4, "host-arm64-linux": 2}


@pytest.mark.parametrize("bad", ["0", "-1", "four", "", "2.5"])
def test_a_slot_count_that_is_not_a_positive_whole_number_is_refused(bad):
    """A count that is not a whole number of 1 or more is refused, naming
    the host."""
    with pytest.raises(remote.ConfigError, match=r"\[slots\] host-arm64-darwin"):
        remote.host_slots(_cp(f"[slots]\nhost-arm64-darwin = {bad}\n"))


# ── where a ready step goes ──────────────────────────────────────────────────

def _home(step, eligible):
    targets = sorted(eligible)
    return targets[placement.index(step, len(targets))]


def test_a_step_goes_home_when_its_home_has_a_free_slot():
    """A step runs at its home host when that host has a free slot, even
    when another host has more free slots."""
    eligible = ["host-arm64-linux", "host-arm64-darwin"]
    table = placement.SlotTable({"host-arm64-linux": 4, "host-arm64-darwin": 1})
    for step in ("one", "two", "three", "libds-darwin-arm64"):
        assert table.choose(step, eligible) == _home(step, eligible)


def test_with_home_full_a_step_goes_where_most_slots_are_free():
    eligible = ["a", "b", "c"]
    table = placement.SlotTable({"a": 1, "b": 2, "c": 3})
    step = next(s for s in (f"s{i}" for i in range(100)) if _home(s, eligible) == "a")
    table.acquire("filler", ["a"])                     # a is full
    assert table.choose(step, eligible) == "c", "c has 3 free, b has 2"


def test_a_tie_is_broken_by_the_step_hash_over_the_tied_hosts():
    eligible = ["a", "b", "c"]
    table = placement.SlotTable({"a": 1, "b": 2, "c": 2})
    table.acquire("filler", ["a"])
    for step in (f"s{i}" for i in range(40)):
        if _home(step, eligible) != "a":
            continue
        tied = ["b", "c"]
        assert table.choose(step, eligible) == tied[placement.index(step, 2)]


def test_images_on_one_host_share_its_slots():
    """Two image targets on one host draw from that host's count, as they
    share its slot trees."""
    table = placement.SlotTable({"host-amd64-linux": 2})
    a = table.acquire("x", ["host-amd64-linux|ds-build:latest"])
    b = table.acquire("y", ["host-amd64-linux|ds-musl:latest"])
    assert {a[1], b[1]} == {1, 2}
    assert table.free("host-amd64-linux") == 0
    assert table.choose("z", ["host-amd64-linux|ds-build:latest"]) is None


def test_the_lowest_free_slot_is_reused():
    """A lightly loaded host keeps using slot 1's tree instead of syncing a
    second one it does not need."""
    table = placement.SlotTable({"h": 3})
    assert table.acquire("a", ["h"]) == ("h", 1)
    assert table.acquire("b", ["h"]) == ("h", 2)
    table.release("h", 1)
    assert table.acquire("c", ["h"]) == ("h", 1)


def test_a_step_with_no_free_slot_waits_and_is_offered_again():
    table = placement.SlotTable({"h": 1})
    table.acquire("first", ["h"])
    got: list = []
    t = threading.Thread(target=lambda: got.append(table.acquire("second", ["h"])))
    t.start()
    time.sleep(0.15)
    assert not got, "a step was given a slot its host does not have free"
    table.release("h", 1)
    t.join(2)
    assert got == [("h", 1)]


# ── the placement test: slots 4/2/1, a synthetic ready set ───────────────────

SLOTS = {"host-amd64-linux": 4, "host-arm64-linux": 2, "host-rv64gc-linux": 1}
ARCH = {"amd64": ["host-amd64-linux|ds-build:latest", "host-amd64-linux"],
        "arm64": ["host-arm64-linux"],
        "riscv64": ["host-rv64gc-linux"]}


def _simulate(ready: list[tuple[str, str, float]], slots: dict[str, int]):
    """Run each (step, arch, seconds) in its own worker through one table, as
    `_remote` does: acquire, hold for the step's length, release. Returns the
    peak number of steps held per host and when each step ended."""
    table = placement.SlotTable(slots)
    gate = threading.Lock()
    now: dict[str, int] = {}
    peak: dict[str, int] = {}
    ended: dict[str, float] = {}
    t0 = time.monotonic()

    def worker(step, arch, secs):
        target, slot = table.acquire(step, ARCH[arch])
        alias = placement.alias_of(target)
        with gate:
            now[alias] = now.get(alias, 0) + 1
            peak[alias] = max(peak.get(alias, 0), now[alias])
            assert now[alias] <= table.size(alias)
        try:
            time.sleep(secs)
        finally:
            with gate:
                now[alias] -= 1
            table.release(alias, slot)
            ended[step] = time.monotonic() - t0

    threads = [threading.Thread(target=worker, args=r) for r in ready]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    return peak, ended


def test_no_host_ever_runs_more_steps_than_its_slots():
    ready = ([(f"amd-{i}", "amd64", 0.05) for i in range(16)]
             + [(f"arm-{i}", "arm64", 0.05) for i in range(8)]
             + [(f"rv-{i}", "riscv64", 0.05) for i in range(4)])
    peak, ended = _simulate(ready, SLOTS)
    assert len(ended) == len(ready)
    assert peak == {"host-amd64-linux": 4, "host-arm64-linux": 2, "host-rv64gc-linux": 1}, peak


def test_a_long_step_on_one_architecture_does_not_hold_up_another():
    """A long riscv64 step does not delay ready amd64 or arm64 steps. 12
    short amd64 steps on 4 slots take three turns; the riscv64 step takes far
    longer than all of them."""
    ready = ([("rv-long", "riscv64", 1.5)]
             + [(f"amd-{i}", "amd64", 0.1) for i in range(12)]
             + [(f"arm-{i}", "arm64", 0.1) for i in range(4)])
    _peak, ended = _simulate(ready, SLOTS)
    others = max(t for s, t in ended.items() if s != "rv-long")
    assert others < 0.9, f"the other architectures finished at {others:.2f}s"
    assert ended["rv-long"] >= 1.5


# ── through exec.run, with ssh and scp faked ─────────────────────────────────

INI = """
[tools]
ssh = /usr/bin/ssh
scp = /usr/bin/scp
docker = /usr/bin/docker

[repo]
rev = 4a91c0f
sync = git -C {root} fetch --quiet origin {ref} && git -C {root} reset --quiet --hard {ref}

[hosts]
host-arm64-linux = /ds-build/ds
host-arm64-darwin = /Volumes/build/ds-build
"""


class FakeFleet:
    """`subprocess.run` for ssh and scp: an ssh sleeps `secs` and records which
    host and slot it ran in; an scp writes the file it was asked to fetch."""

    def __init__(self, secs: float, hang: str | None = None):
        self.secs = secs
        # A step whose recipe times out, and whose reap then finds it alive.
        self.hang = hang
        self.real = subprocess.run
        self.gate = threading.Lock()
        self.now: dict[str, set[int]] = {}
        self.peak: dict[str, int] = {}
        self.overlap_in_a_slot = False
        self.handles: list[str] = []
        # When each host's recipes ended, on the monotonic clock.
        self.ended: dict[str, list[float]] = {}

    def __call__(self, argv, *args, **kwargs):
        if not isinstance(argv, list) or argv[0] not in ("/usr/bin/ssh", "/usr/bin/scp"):
            return self.real(argv, *args, **kwargs)
        if argv[0] == "/usr/bin/scp":
            Path(argv[-1]).write_text(argv[-2])
            return subprocess.CompletedProcess(argv, 0, "", "")
        alias, command = argv[-2], argv[-1]
        if command.startswith("ls ") or " -O " in " ".join(argv):
            return subprocess.CompletedProcess(argv, 0, "", "")
        if "kill -TERM" in command:                       # `_reap_bare`
            return subprocess.CompletedProcess(argv, 0, "ALIVE\n", "")
        self.handles += re.findall(r"build-[A-Za-z0-9_.-]+(?=\.pgid)", command)
        if self.hang and f"build-{self.hang}-" in command:
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout") or 0)
        slot = int(re.search(r"\.slots/(\d+)", command).group(1))
        with self.gate:
            held = self.now.setdefault(alias, set())
            if slot in held:
                self.overlap_in_a_slot = True
            held.add(slot)
            self.peak[alias] = max(self.peak.get(alias, 0), len(held))
        time.sleep(self.secs)
        with self.gate:
            self.now[alias].discard(slot)
            self.ended.setdefault(alias, []).append(time.monotonic())
        return subprocess.CompletedProcess(argv, 0, "", "")


def _fleet_session(tmp_path, monkeypatch, slots_ini: str, steps: int,
                   hosts=("host-arm64-linux", "host-arm64-darwin")):
    import pyds
    from build_unit.cli import DIALECT_FILE, RULES_DIR
    from build_unit.effects import builtin_registry
    from build_unit.session import Session

    (tmp_path / "build.ini").write_text(INI + slots_ini)
    monkeypatch.setenv("BUILD_INI", str(tmp_path / "build.ini"))
    monkeypatch.delenv(remote.RUN_ID_ENV, raising=False)
    eng = pyds.Engine()
    eng.load_dsc(pyds.compile("use build_unit\n" + (RULES_DIR / "scheduler.ds").read_text(),
                              file="scheduler.ds", search_path=[RULES_DIR],
                              dialect_files=[DIALECT_FILE]))
    s = Session(eng, builtin_registry(root=tmp_path)).attach()
    hosts = list(hosts)
    for h in hosts:
        s.engine.assert_("Target", name=h)
        s.engine.assert_("Cap", target=h, token="arm64")
    names = [f"s{i}" for i in range(steps)]
    for n in names:
        s.engine.assert_("Step", id=n, tool="", argv="make", require="arm64", effect="")
        s.engine.assert_("Output", name=f"{n}.o", step=n, pathname=f"out/{n}.o")
        s.engine.assert_("Requires", step=n, token="arm64")
    s.engine.pump()
    for n in names:
        s.engine.assert_("Placement", step=n, target=_home(n, hosts))
    s.engine.pump()
    return s, names


def _dispatch_all(s, names, jobs):
    from build_unit.session import Deferred
    deferred = []
    for n in names:
        got = s.registry.dispatch(s, "exec.run", {"step": n, "argv": "make", "step_key": ""})
        assert isinstance(got, Deferred)
        deferred.append(got)
    s.jobs = jobs
    started = time.monotonic()
    s._settle(deferred)
    s.engine.pump()
    return time.monotonic() - started


def test_remote_steps_fill_every_slot_and_no_more(tmp_path, monkeypatch):
    fake = FakeFleet(0.3)
    monkeypatch.setattr(subprocess, "run", fake)
    s, names = _fleet_session(tmp_path, monkeypatch,
                              "\n[slots]\nhost-arm64-linux = 2\n", steps=6)
    try:
        took = _dispatch_all(s, names, jobs=6)
        assert all(s.tape["StepResult"].one(step=n).slots["exit"] == 0 for n in names), \
            s.errors_out
        assert fake.peak == {"host-arm64-linux": 2, "host-arm64-darwin": 1}, fake.peak
        assert not fake.overlap_in_a_slot, "two steps ran in one slot's tree at once"
        # Three slots for six 0.3 s steps: two turns. One step per host would
        # take three turns, and one at a time six.
        assert took < 0.85, f"{took:.2f}s"
        # The record says where each step ran, and the slot it ran in is one
        # that host has.
        for n in names:
            alias, slot = s.slot_of[n]
            assert s.tape["Placement"].one(step=n).slots["target"] == alias
            assert 1 <= slot <= {"host-arm64-linux": 2, "host-arm64-darwin": 1}[alias]
    finally:
        s.close()


def test_without_slots_each_host_runs_one_step_at_a_time(tmp_path, monkeypatch):
    """Absent `[slots]` is 1 per host."""
    fake = FakeFleet(0.1)
    monkeypatch.setattr(subprocess, "run", fake)
    s, names = _fleet_session(tmp_path, monkeypatch, "", steps=4)
    try:
        _dispatch_all(s, names, jobs=4)
        assert fake.peak == {"host-arm64-linux": 1, "host-arm64-darwin": 1}, fake.peak
        assert {s.slot_of[n][1] for n in names} == {1}
    finally:
        s.close()


def test_at_one_job_every_step_runs_at_home(tmp_path, monkeypatch):
    """`--jobs 1`, the default for a graph that does not declare `Concurrent`:
    nothing is ever busy when a step is placed, so every step goes home and the
    record's Placement facts are the ones keying wrote."""
    fake = FakeFleet(0.0)
    monkeypatch.setattr(subprocess, "run", fake)
    s, names = _fleet_session(tmp_path, monkeypatch,
                              "\n[slots]\nhost-arm64-linux = 2\n", steps=6)
    try:
        _dispatch_all(s, names, jobs=1)
        hosts = ["host-arm64-linux", "host-arm64-darwin"]
        for n in names:
            assert s.slot_of[n] == (_home(n, hosts), 1)
            assert s.tape["Placement"].one(step=n).slots["target"] == _home(n, hosts)
    finally:
        s.close()


# ── a step that would only wait for a slot does not hold a worker ──────
#
# The pool is `--jobs` wide. A step is started only once its claim on a slot
# holds, so a full host's waiting steps hold no worker an idle host's steps
# need. The tests above give each step a thread or a worker of its own; these
# share one pool.

def test_try_acquire_never_waits():
    table = placement.SlotTable({"h": 1})
    assert table.try_acquire("a", ["h"]) == ("h", 1)
    started = time.monotonic()
    assert table.try_acquire("b", ["h"]) is None
    assert time.monotonic() - started < 0.05
    table.block("h", 1, "a timed out unreaped")
    with pytest.raises(placement.SlotsBlocked):
        table.try_acquire("c", ["h"])


def test_a_step_kept_back_starts_when_one_finishes():
    """The session's half: `claim` false keeps a step back, a finished step
    offers it again, and no more run at once than the claims allow."""
    from build_unit.handlers import Registry
    from build_unit.session import Deferred, Session

    s = Session(object(), Registry(), jobs=4)
    token = threading.Semaphore(1)
    gate = threading.Lock()
    live, peak, applied = [0], [0], []

    def make(key):
        def claim():
            return token.acquire(blocking=False)

        def work():
            with gate:
                live[0] += 1
                peak[0] = max(peak[0], live[0])
            time.sleep(0.05)
            with gate:
                live[0] -= 1
            token.release()
            return key
        return Deferred(key=key, work=work, apply=applied.append, claim=claim)

    try:
        for k in ("a", "b", "c"):
            s._offer(make(k))
        assert len(s._parked) == 2
        for _ in range(50):
            if not s._inflight and not s._parked:
                break
            s._collect(block=True)
    finally:
        s._stop_pool(wait=True)
    assert sorted(applied) == ["a", "b", "c"] and peak[0] == 1


def test_a_step_waiting_for_a_slot_nothing_holds_is_a_stall_not_a_hang():
    from build_unit.handlers import Registry
    from build_unit.session import Deferred, Session, Stalled

    s = Session(object(), Registry(), jobs=2)
    s._offer(Deferred(key="x", work=lambda: 0, apply=lambda r: None,
                      claim=lambda: False))
    with pytest.raises(Stalled, match="wait for a slot"):
        s._advance()


def _arch_session(tmp_path, monkeypatch, slots_ini: str, steps):
    """A session whose steps each require a token only one host has: (step,
    host) pairs, so where each may run is fixed and only WHEN is in question."""
    import pyds
    from build_unit.cli import DIALECT_FILE, RULES_DIR
    from build_unit.effects import builtin_registry
    from build_unit.session import Session

    (tmp_path / "build.ini").write_text(INI + slots_ini)
    monkeypatch.setenv("BUILD_INI", str(tmp_path / "build.ini"))
    monkeypatch.delenv(remote.RUN_ID_ENV, raising=False)
    eng = pyds.Engine()
    eng.load_dsc(pyds.compile("use build_unit\n" + (RULES_DIR / "scheduler.ds").read_text(),
                              file="scheduler.ds", search_path=[RULES_DIR],
                              dialect_files=[DIALECT_FILE]))
    s = Session(eng, builtin_registry(root=tmp_path)).attach()
    for h in sorted({h for _, h in steps}):
        s.engine.assert_("Target", name=h)
        s.engine.assert_("Cap", target=h, token=f"only-{h}")
    for n, h in steps:
        s.engine.assert_("Step", id=n, tool="", argv="make", require=f"only-{h}", effect="")
        s.engine.assert_("Output", name=f"{n}.o", step=n, pathname=f"out/{n}.o")
        s.engine.assert_("Requires", step=n, token=f"only-{h}")
    s.engine.pump()
    for n, h in steps:
        s.engine.assert_("Placement", step=n, target=h)
    s.engine.pump()
    return s, [n for n, _ in steps]


def _pipeline(s, names, jobs):
    """Dispatch every step and drive them as `Session.run`'s pipelined loop
    does: offered in order, kept back while their claim says not yet, started
    as steps finish. Returns when it began, on the monotonic clock."""
    from build_unit.session import Deferred
    deferred = []
    for n in names:
        got = s.registry.dispatch(s, "exec.run", {"step": n, "argv": "make", "step_key": ""})
        assert isinstance(got, Deferred)
        deferred.append(got)
    s.jobs = jobs
    began = time.monotonic()
    try:
        for d in deferred:
            s._offer(d)
        for _ in range(1000):
            if not s._inflight and not s._parked:
                break
            s._collect(block=True)
        s.engine.pump()
    finally:
        s._stop_pool(wait=True)
    return began


def test_a_full_host_does_not_hold_the_workers_an_idle_host_needs(tmp_path, monkeypatch):
    """Five steps for a one-slot host are offered first, four for a four-slot
    host after them, and the pool has five workers, the sum of the slots. The
    four-slot host's steps run at once, beside the first of the five; they do
    not wait for the one-slot host's backlog."""
    fake = FakeFleet(0.3)
    monkeypatch.setattr(subprocess, "run", fake)
    steps = ([(f"rv{i}", "host-arm64-linux") for i in range(5)]
             + [(f"amd{i}", "host-arm64-darwin") for i in range(4)])
    s, names = _arch_session(tmp_path, monkeypatch, "\n[slots]\nhost-arm64-darwin = 4\n", steps)
    try:
        began = _pipeline(s, names, jobs=5)
        assert all(s.tape["StepResult"].one(step=n).slots["exit"] == 0 for n in names), \
            s.errors_out
        assert fake.peak == {"host-arm64-linux": 1, "host-arm64-darwin": 4}, fake.peak
        assert not fake.overlap_in_a_slot
        idle_host = max(fake.ended["host-arm64-darwin"]) - began
        full_host = max(fake.ended["host-arm64-linux"]) - began
        # One turn of 0.3 s: the four-slot host's steps do not wait for the
        # one-slot host's backlog.
        assert idle_host < 0.5, f"the idle host's steps ended at {idle_host:.2f}s"
        assert full_host >= 1.4, f"the one-slot host ran its five in {full_host:.2f}s"
    finally:
        s.close()


# ── a step that cannot be reaped blocks its slot, not its host ───────────────

def test_a_blocked_slot_is_never_handed_out_again():
    table = placement.SlotTable({"h": 2})
    target, slot = table.acquire("hung", ["h"])
    table.block("h", slot, "hung timed out unreaped")
    table.release("h", slot)                 # the worker's finally: a no-op on a blocked slot
    assert table.acquire("next", ["h"]) == ("h", 2)
    table.release("h", 2)
    assert table.acquire("again", ["h"]) == ("h", 2), "slot 1 came back"
    assert table.blocked() == {"h": {1: "hung timed out unreaped"}}


def test_a_step_whose_every_slot_is_blocked_fails_rather_than_waits():
    table = placement.SlotTable({"h": 1, "g": 1})
    table.acquire("x", ["h"])
    table.block("h", 1, "x timed out unreaped")
    # Another host it may use keeps it waiting, not failing...
    assert table.choose("y", ["h", "g"]) == "g"
    # ...but with nothing else, there is no slot that will ever be released.
    with pytest.raises(placement.SlotsBlocked, match="h slot 1: x timed out unreaped"):
        table.acquire("z", ["h"])


def test_a_waiting_step_fails_when_its_last_slot_is_blocked():
    """A step waiting for a slot fails once the last slot it may use is
    blocked."""
    table = placement.SlotTable({"h": 1})
    table.acquire("hung", ["h"])
    got: list = []

    def wait_for_it():
        try:
            got.append(table.acquire("waiter", ["h"]))
        except placement.SlotsBlocked as e:
            got.append(e)

    t = threading.Thread(target=wait_for_it)
    t.start()
    time.sleep(0.1)
    table.block("h", 1, "hung timed out unreaped")
    t.join(2)
    assert len(got) == 1 and isinstance(got[0], placement.SlotsBlocked), got


def test_the_handle_names_the_slot(monkeypatch):
    monkeypatch.delenv(remote.RUN_ID_ENV, raising=False)
    key = "6a0ef0e03153" + "0" * 52
    assert remote.step_handle("s", key) == "build-s-6a0ef0e03153"
    assert remote.step_handle("s", key, slot=2) == "build-s-6a0ef0e03153-s2"
    monkeypatch.setenv(remote.RUN_ID_ENV, "run.1")
    assert remote.step_handle("s", key, slot=3) == "build-s-6a0ef0e03153-run.1-s3"


def test_an_unreaped_step_blocks_its_slot_and_the_host_carries_on(tmp_path, monkeypatch):
    """The reaper's block, per slot. s0 times out and its reap finds it still alive:
    slot 1 is never used again in the build, and every later step on the host
    runs in slot 2."""
    monkeypatch.setenv("BUILD_STEP_TIMEOUT", "30")
    fake = FakeFleet(0.0, hang="s0")
    monkeypatch.setattr(subprocess, "run", fake)
    s, names = _fleet_session(tmp_path, monkeypatch,
                              "\n[slots]\nhost-arm64-linux = 2\n", steps=4,
                              hosts=("host-arm64-linux",))
    try:
        _dispatch_all(s, names, jobs=1)
        from build_unit.effects import BUILD_RC_TIMEOUT
        assert s.tape["StepResult"].one(step="s0").slots["exit"] == BUILD_RC_TIMEOUT
        assert s.slot_of["s0"] == ("host-arm64-linux", 1)
        for n in names[1:]:
            assert s.tape["StepResult"].one(step=n).slots["exit"] == 0, s.errors_out
            assert s.slot_of[n] == ("host-arm64-linux", 2), n
        assert any("slot 1" in e and "could not be reaped" in e for e in s.errors_out), \
            s.errors_out
        assert s.fleet.blocked() == {"host-arm64-linux": {1: "s0 timed out unreaped"}}
        assert any(h.startswith("build-s0-") and h.endswith("-s1") for h in fake.handles), \
            fake.handles
    finally:
        s.close()


def test_with_its_only_slot_blocked_a_step_fails_saying_why(tmp_path, monkeypatch):
    monkeypatch.setenv("BUILD_STEP_TIMEOUT", "30")
    fake = FakeFleet(0.0, hang="s0")
    monkeypatch.setattr(subprocess, "run", fake)
    s, names = _fleet_session(tmp_path, monkeypatch, "", steps=2,
                              hosts=("host-arm64-linux",))
    try:
        _dispatch_all(s, names, jobs=1)
        assert s.tape["StepResult"].one(step="s1").slots["exit"] != 0
        assert any("s1" in e and "blocked" in e for e in s.errors_out), s.errors_out
        assert "s1" not in s.slot_of, "a step that never got a slot was given one"
    finally:
        s.close()
