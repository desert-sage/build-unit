# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""`{jobs}`: the parallel jobs a step may take where it runs, out of the key.

What holds it:

* the rule: the cores, capped by memory at `GIB_PER_JOB` a job, shared among
  the steps the host runs at once, never below 1;
* the probe a placed step's host answers, read strictly: no core count is a
  failure, not a guess, and missing memory lines count the cores alone;
* a local step's argv gets this machine's count, shared by `--jobs`, at every
  occurrence, and the step key is made from the argv that says `{jobs}`, so it
  is the same whatever the count;
* a placed step's host is probed once per build, and a host that cannot say
  its cores fails the step that asked.
"""
import configparser
import subprocess
import sys
import types
from pathlib import Path

import pytest

pyds = pytest.importorskip("pyds")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_unit import Session, jobs, remote                      # noqa: E402
from build_unit import effects                                    # noqa: E402
from build_unit.effects import builtin_registry, materialize, step_key  # noqa: E402
from build_unit.handlers import EffectError                       # noqa: E402
from test_v2_p6 import SRC                                        # noqa: E402

GIB = 1 << 30


# ── the rule ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("cores, memory, steps, want", [
    (4, 4 * GIB, 1, 2),          # memory caps it: 4 GiB holds two jobs
    (4, None, 1, 4),             # memory unknown: the cores alone
    (64, 256 * GIB, 6, 10),      # a host's six slots share its 64 cores
    (8, 64 * GIB, 16, 1),        # more slots than cores: still one each
    (16, 1 * GIB, 1, 1),         # too little memory for one: still one
    (0, None, 1, 1),             # no cores said: one, never zero
])
def test_the_count(cores, memory, steps, want):
    assert jobs.count(jobs.Resources(cores, memory), steps) == want


def test_the_count_is_never_more_than_the_cores():
    assert jobs.count(jobs.Resources(2, 1024 * GIB), 1) == 2


# ── the probe ─────────────────────────────────────────────────────────────────

def test_the_probe_reads_cores_and_memory():
    got = jobs.parse("8\n2097152\n4096\n")
    assert got == jobs.Resources(8, 2097152 * 4096)


def test_a_host_without_memory_lines_counts_its_cores():
    assert jobs.parse("8\n") == jobs.Resources(8, None)
    assert jobs.parse("8\nundefined\n4096\n") == jobs.Resources(8, None)


@pytest.mark.parametrize("out", ["", "\n", "x\n1\n4096\n", "0\n"])
def test_no_core_count_is_refused(out):
    with pytest.raises(ValueError):
        jobs.parse(out)


def test_the_probe_is_posix_getconf():
    assert "_NPROCESSORS_ONLN" in jobs.PROBE and "getconf" in jobs.PROBE


# ── a local step ──────────────────────────────────────────────────────────────

@pytest.fixture
def s(tmp_path):
    eng = pyds.from_source(SRC)
    sess = Session(eng, builtin_registry(root=tmp_path)).attach()
    sess.engine.assert_("Product", name="a.c", pathname="src/a.c", digest="d-a")
    sess.engine.assert_("Product", name="cc", pathname="cc", digest="d-cc")
    sess.engine.assert_("Step", id="s", tool="cc", argv="make -j{jobs} -l{jobs}")
    sess.engine.assert_("Output", name="o", step="s", pathname="o")
    sess.engine.assert_("Consumes", step="s", product="a.c")
    sess.engine.pump()
    yield sess
    sess.close()


def _here(monkeypatch, cores, memory=None):
    monkeypatch.setattr(jobs, "local", lambda: jobs.Resources(cores, memory))


def test_a_local_step_gets_this_machines_count_at_every_occurrence(s, monkeypatch):
    _here(monkeypatch, 8)
    assert materialize("make -j{jobs} -l{jobs}", s, "s") == "make -j8 -l8"


def test_the_builds_width_shares_the_machine(s, monkeypatch):
    _here(monkeypatch, 8)
    s.jobs = 4
    assert materialize("make -j{jobs}", s, "s") == "make -j2"


def test_the_key_is_the_same_whatever_the_count(s, monkeypatch):
    _here(monkeypatch, 2)
    two = (step_key(s, "s").digest, materialize("make -j{jobs}", s, "s"))
    _here(monkeypatch, 32)
    many = (step_key(s, "s").digest, materialize("make -j{jobs}", s, "s"))
    assert two[0] == many[0]
    assert (two[1], many[1]) == ("make -j2", "make -j32")


def test_the_machine_reads_itself():
    got = jobs.local()
    assert got.cores >= 1
    assert got.memory is None or got.memory > 0


# ── a placed step's host ──────────────────────────────────────────────────────

def _cp():
    cp = configparser.ConfigParser(interpolation=None)
    cp.read_string("[tools]\nssh = ssh\n")
    return cp


def test_a_host_is_probed_once_per_build(monkeypatch):
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "12\n4194304\n4096\n", "")
    monkeypatch.setattr(effects.subprocess, "run", run)
    session = types.SimpleNamespace(host_resources={})
    tgt = remote.parse_target("host-arm64-linux|ds-build:latest")
    first = effects._host_resources(session, _cp(), tgt, 30)
    again = effects._host_resources(session, _cp(), tgt, 30)
    assert first == again == jobs.Resources(12, 4194304 * 4096)
    assert len(calls) == 1
    # On the bare host, whatever image the step runs in.
    assert calls[0][-2:] == ["host-arm64-linux", jobs.PROBE]


def test_a_host_that_cannot_say_its_cores_fails_the_step(monkeypatch):
    monkeypatch.setattr(effects.subprocess, "run", lambda argv, **kw:
                        subprocess.CompletedProcess(argv, 127, "", "getconf: not found"))
    session = types.SimpleNamespace(host_resources={})
    with pytest.raises(EffectError, match="getconf: not found"):
        effects._host_resources(session, _cp(), remote.parse_target("h"), 30)
    assert session.host_resources == {}
