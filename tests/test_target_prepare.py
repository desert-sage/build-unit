# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""A container target is prepared when its first step is placed there.

build.ini's `[docker] prepare` is a command build-unit runs once per build per
`alias|image` target, on this machine, before the first step that runs there.
The target's other steps wait for it; every other target's steps run
meanwhile. A failed preparation fails the steps that can run only there, and a
step with another target moves to it.

Through `exec.run` and `Session`'s pipelined loop, with ssh and scp faked as in
test_fleet_slots.py, and the preparation a real script that logs each call and
sleeps or fails by the image it is given.
"""
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit import remote                                     # noqa: E402

INI = """
[tools]
ssh = /usr/bin/ssh
scp = /usr/bin/scp
docker = /usr/bin/docker

[repo]
rev = 4a91c0f
sync = git -C {{root}} fetch --quiet origin {{ref}} && git -C {{root}} reset --quiet --hard {{ref}}

[hosts]
host-arm64-linux = /ds-build/ds
host-arm64-darwin = /Volumes/build/ds-build

[slots]
host-arm64-linux = 2
host-arm64-darwin = 4

[docker]
prepare = /bin/sh {script} {{alias}} {{image}}
"""

# Logs each call, then: an image named slow* takes 0.8 s, bad* exits 3 saying
# why, anything else is ready at once.
PREPARE = """\
echo "$1 $2" >> "{log}"
case "$2" in
  slow*) sleep 0.8 ;;
  bad*)  echo "no such image $2 on $1"; exit 3 ;;
esac
"""


class FakeFleet:
    """`subprocess.run` for ssh and scp: an ssh recipe sleeps `secs` and
    records when each host's recipes ended; an scp writes the file it was asked
    to fetch. Anything else, the preparation among it, runs for real."""

    def __init__(self, secs: float):
        self.secs = secs
        self.real = subprocess.run
        self.gate = threading.Lock()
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
        time.sleep(self.secs)
        with self.gate:
            self.ended.setdefault(alias, []).append(time.monotonic())
        return subprocess.CompletedProcess(argv, 0, "", "")


def _session(tmp_path, monkeypatch, caps: dict[str, list[str]],
             steps: list[tuple[str, str]], prepare: bool = True):
    """A session over `caps` (target -> tokens), with each step requiring one
    token: (step, token) pairs."""
    import pyds
    from build_unit.cli import DIALECT_FILE, RULES_DIR
    from build_unit.effects import builtin_registry
    from build_unit.session import Session

    log = tmp_path / "prepared.log"
    script = tmp_path / "prepare.sh"
    script.write_text(PREPARE.format(log=log))
    ini = INI.format(script=script)
    if not prepare:
        ini = ini.replace("[docker]\nprepare", "[docker]\n# prepare")
    (tmp_path / "build.ini").write_text(ini)
    monkeypatch.setenv("BUILD_INI", str(tmp_path / "build.ini"))
    monkeypatch.delenv(remote.RUN_ID_ENV, raising=False)
    eng = pyds.Engine()
    eng.load_dsc(pyds.compile("use build_unit\n" + (RULES_DIR / "scheduler.ds").read_text(),
                              file="scheduler.ds", search_path=[RULES_DIR],
                              dialect_files=[DIALECT_FILE]))
    s = Session(eng, builtin_registry(root=tmp_path)).attach()
    for target, tokens in caps.items():
        s.engine.assert_("Target", name=target)
        for t in tokens:
            s.engine.assert_("Cap", target=target, token=t)
    for n, token in steps:
        s.engine.assert_("Step", id=n, tool="", argv="make", require=token, effect="")
        s.engine.assert_("Output", name=f"{n}.o", step=n, pathname=f"out/{n}.o")
        s.engine.assert_("Requires", step=n, token=token)
    s.engine.pump()
    for n, token in steps:
        home = sorted(t for t, toks in caps.items() if token in toks)[0]
        s.engine.assert_("Placement", step=n, target=home)
    s.engine.pump()
    return s, [n for n, _ in steps], log


def _pipeline(s, names, jobs):
    """Every step dispatched and driven as `Session.run`'s pipelined loop does.
    Returns when it began, on the monotonic clock."""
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


def _exit(s, step: str) -> int:
    return s.tape["StepResult"].one(step=step).slots["exit"]


SLOW = "host-arm64-linux|slow:1"
BAD = "host-arm64-linux|bad:1"
FAST = "host-arm64-darwin|fast:1"


def test_a_slow_preparation_holds_only_its_own_targets_steps(tmp_path, monkeypatch):
    """One target's preparation takes 0.8 s; the
    other target's four steps finish before it does, and its own two steps run
    after it, once it is prepared."""
    fake = FakeFleet(0.2)
    monkeypatch.setattr(subprocess, "run", fake)
    steps = ([(f"slow{i}", "on-slow") for i in range(2)]
             + [(f"fast{i}", "on-fast") for i in range(4)])
    s, names, log = _session(tmp_path, monkeypatch,
                             {SLOW: ["on-slow"], FAST: ["on-fast"]}, steps)
    try:
        began = _pipeline(s, names, jobs=6)
        assert all(_exit(s, n) == 0 for n in names), s.errors_out
        fast_done = max(fake.ended["host-arm64-darwin"]) - began
        slow_done = min(fake.ended["host-arm64-linux"]) - began
        assert fast_done < 0.7, f"the ready target's steps ended at {fast_done:.2f}s"
        assert slow_done >= 0.8 + 0.2, f"a step ran before its target was prepared: {slow_done:.2f}s"
        # Once per target per build, whatever number of steps it has.
        assert sorted(log.read_text().splitlines()) == [
            "host-arm64-darwin fast:1", "host-arm64-linux slow:1"]
        # The record says what was prepared, and how.
        rows = {f.slots["target"]: f.slots for f in s.tape["Prepared"].where()}
        assert set(rows) == {SLOW, FAST}
        assert rows[SLOW]["exit"] == 0 and rows[SLOW]["ms"] >= 800
        assert rows[SLOW]["command"].endswith("host-arm64-linux slow:1")
    finally:
        s.close()


def test_a_failed_preparation_fails_only_its_own_targets_steps(tmp_path, monkeypatch):
    """The target that cannot be prepared fails the
    steps that can run only there, with its exit status and what it said, and
    the other target's steps pass."""
    fake = FakeFleet(0.0)
    monkeypatch.setattr(subprocess, "run", fake)
    steps = ([(f"bad{i}", "on-bad") for i in range(2)]
             + [(f"fast{i}", "on-fast") for i in range(2)])
    s, names, log = _session(tmp_path, monkeypatch,
                             {BAD: ["on-bad"], FAST: ["on-fast"]}, steps)
    try:
        _pipeline(s, names, jobs=4)
        assert [_exit(s, n) for n in names] == [3, 3, 0, 0], s.errors_out
        said = [e for e in s.errors_out if BAD in e]
        assert len(said) == 2, s.errors_out
        assert all("exit 3" in e and "no such image bad:1 on host-arm64-linux" in e
                   for e in said), said
        # Prepared once, not once per step.
        assert log.read_text().splitlines().count("host-arm64-linux bad:1") == 1
        assert "host-arm64-linux" not in fake.ended, "a step ran on the failed target"
        assert s.tape["Prepared"].one(target=BAD).slots["exit"] == 3
    finally:
        s.close()


def test_a_step_with_another_target_moves_there(tmp_path, monkeypatch):
    """A step eligible on both targets, whose home fails to prepare, runs on
    the other one."""
    from build_unit import placement
    fake = FakeFleet(0.0)
    monkeypatch.setattr(subprocess, "run", fake)
    # Steps whose home, the SlotTable's first choice, is the failing target, so
    # each one is placed there first and has to move.
    targets = sorted([BAD, FAST])
    homed = [n for n in (f"s{i}" for i in range(50))
             if targets[placement.index(n, 2)] == BAD][:3]
    assert len(homed) == 3
    s, names, log = _session(tmp_path, monkeypatch,
                             {BAD: ["arm64"], FAST: ["arm64"]},
                             [(n, "arm64") for n in homed])
    try:
        _pipeline(s, names, jobs=3)
        assert all(_exit(s, n) == 0 for n in names), s.errors_out
        assert all(s.slot_of[n][0] == "host-arm64-darwin" for n in names), s.slot_of
        assert "host-arm64-linux bad:1" in log.read_text().splitlines()
        assert "host-arm64-linux" not in fake.ended
    finally:
        s.close()


def test_without_prepare_nothing_is_prepared(tmp_path, monkeypatch):
    """No `[docker] prepare`: a container target's steps run with no
    preparation."""
    fake = FakeFleet(0.0)
    monkeypatch.setattr(subprocess, "run", fake)
    s, names, log = _session(tmp_path, monkeypatch, {BAD: ["on-bad"]},
                             [("s0", "on-bad")], prepare=False)
    try:
        _pipeline(s, names, jobs=1)
        assert _exit(s, "s0") == 0, s.errors_out
        assert not log.exists()
        assert list(s.tape["Prepared"].where()) == []
    finally:
        s.close()


# ── remote.target_prepare ───────────────────────────────────────────────────

def _cp(prepare: str):
    import configparser
    cp = configparser.ConfigParser(interpolation=None)
    cp.read_string(f"[docker]\nprepare = {prepare}\n")
    return cp


def test_the_placeholders_are_filled_in_shell_quoted():
    got = remote.target_prepare(_cp("ensure {alias} {image}"),
                                remote.parse_target("h|ds-build:amd64 x"))
    assert got == "ensure h 'ds-build:amd64 x'"


def test_a_bare_host_has_nothing_to_prepare():
    assert remote.target_prepare(_cp("ensure {alias}"), remote.parse_target("h")) == ""


def test_an_unknown_placeholder_is_refused():
    with pytest.raises(ValueError, match="the only placeholders are"):
        remote.target_prepare(_cp("ensure {host}"), remote.parse_target("h|i:1"))
