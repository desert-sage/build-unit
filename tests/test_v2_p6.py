# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""The step key's sections, Env and Capture, stamps, and Materialized.

* the step key folds the declared output names, so two steps differing only
  in what they produce do not collide;
* `Env` and `Capture` set a variable for one step and redirect a stream to a
  declared output, and both are in the key;
* a stamp carries its step key, so an aggregate's identity records which
  evidence produced it;
* `Materialized` puts the command that ran in the record, not the template.

Real subprocesses against a real filesystem, as with the other effects tests.
"""
import json
import shutil
import sys
from pathlib import Path

import pytest

pyds = pytest.importorskip("pyds")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit import Session                                    # noqa: E402
from build_unit.effects import (builtin_registry, hash_file,      # noqa: E402
                                materialize, step_key)
from build_unit.session import Deferred                           # noqa: E402

SRC = """use default

service cache.key:
    "Key a step."
    kwarg step: String
    no response

service exec.run:
    "Run a step."
    kwarg step:     String
    kwarg argv:     String
    kwarg step_key: String
    no response

schema Product scope logical:
    name:     String key
    pathname: String mutable
    digest:   String mutable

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

schema StepKey scope logical:
    step:     String key
    step_key: String mutable

schema StepResult scope logical:
    step: String key
    exit: Int mutable

schema StepOutput scope logical:
    name:     String key
    step:     String mutable
    pathname: String mutable
    digest:   String mutable

schema Dispatched scope logical:
    step: String key

schema Cached scope logical:
    name:     String key
    step_key: String mutable
    pathname: String mutable
    digest:   String mutable

schema Stamp scope logical:
    step: String key

schema Report scope logical:
    step:   String key
    format: String mutable
    output: String mutable

schema CaseFailed scope logical:
    step:    String key
    name:    String key
    message: String mutable

schema Env scope logical:
    step:  String key
    name:  String key
    val:   String mutable

schema Capture scope logical:
    step:   String key
    stream: String key
    output: String mutable

schema Workdir scope logical:
    step: String key
    dir:  String mutable

schema Materialized scope logical:
    step: String key
    argv: String mutable

# Harness-asserted like Dispatched/StepResult/Materialized above, so exec.run
# requires it to exist exactly as it requires those. This miniature stands in for
# rules/scheduler.ds; a fact the scheduler grew has to grow here too, or every
# test in this file dies on the assert rather than on its own subject.
schema Timing scope logical:
    step: String key
    ms:   Int mutable

# And Ran beside it, when the subprocess ran, for a partner's windows.
schema Ran scope logical:
    step:  String key
    began: Int mutable
    ended: Int mutable

# Harness-asserted by cache.key, so this miniature needs them for the same
# reason it needs Timing: exec.run and cache.key assert into whatever engine
# they are given.
schema Placement scope logical:
    step:   String key
    target: String mutable

schema Unplaceable scope logical:
    step:    String key
    require: String mutable
"""


@pytest.fixture
def s(tmp_path):
    eng = pyds.from_source(SRC)
    sess = Session(eng, builtin_registry(root=tmp_path)).attach()
    sess.engine.assert_("Product", name="a.c", pathname="src/a.c", digest="d-a")
    sess.engine.assert_("Product", name="b.c", pathname="src/b.c", digest="d-b")
    sess.engine.assert_("Product", name="cc", pathname="cc", digest="d-cc")
    yield sess
    sess.close()


def _run(session, step, argv, key=""):
    """Dispatch exec.run and settle it, as the drain loop does."""
    got = session.registry.dispatch(session, "exec.run",
                                    {"step": step, "argv": argv, "step_key": key})
    if isinstance(got, Deferred):
        session._settle([got])
    session.engine.pump()


def _exit(session, step="s"):
    return session.tape["StepResult"].one(step=step).slots["exit"]


# ── the key gains the declared outputs ───────────────────────────────

def test_two_steps_differing_only_in_declared_outputs_do_not_collide(s):
    """Argv usually names its own output (`-o foo.o`), but the `{outputs}`
    token means it need not, so the key folds the output names."""
    s.engine.assert_("Step", id="one", tool="cc", argv="cc -c")
    s.engine.assert_("Output", name="one.o", step="one", pathname="one.o")
    s.engine.assert_("Consumes", step="one", product="a.c")
    s.engine.assert_("Step", id="two", tool="cc", argv="cc -c")
    s.engine.assert_("Output", name="two.o", step="two", pathname="two.o")
    s.engine.assert_("Consumes", step="two", product="a.c")
    s.engine.pump()
    assert step_key(s, "one").digest != step_key(s, "two").digest


def test_an_env_row_changes_the_key(s):
    """Two steps differing only in environment are two keys."""
    s.engine.assert_("Step", id="s", tool="cc", argv="cc -c")
    s.engine.assert_("Output", name="o", step="s", pathname="o")
    s.engine.assert_("Consumes", step="s", product="a.c")
    s.engine.pump()
    bare = step_key(s, "s").digest
    s.engine.assert_("Env", step="s", name="CFLAGS", val="-O2")
    s.engine.pump()
    assert step_key(s, "s").digest != bare


def test_a_capture_row_changes_the_key(s):
    s.engine.assert_("Step", id="s", tool="cc", argv="cc -c")
    s.engine.assert_("Output", name="o", step="s", pathname="o")
    s.engine.assert_("Consumes", step="s", product="a.c")
    s.engine.pump()
    bare = step_key(s, "s").digest
    s.engine.assert_("Capture", step="s", stream="stdout", output="o")
    s.engine.pump()
    assert step_key(s, "s").digest != bare


def test_the_env_section_is_omitted_when_empty(s, monkeypatch):
    """A step using neither env nor capture hashes as if neither section
    existed. Checked by folding the composition by hand — if the section were
    written as an empty marker, this diverges.

    DS_IMAGE is cleared: a container may set it, and the pin must not depend
    on where it runs.
    """
    import hashlib
    monkeypatch.delenv("DS_IMAGE", raising=False)
    s.engine.assert_("Step", id="s", tool="cc", argv="cc -c a.c")
    s.engine.assert_("Output", name="o", step="s", pathname="o")
    s.engine.assert_("Consumes", step="s", product="a.c")
    s.engine.pump()
    from build_unit import effects
    h = hashlib.sha256()
    h.update(b"cc -c a.c\0d-cc\0d-a\0tc\0")
    h.update(effects._toolchain(s).encode())
    h.update(b"\0out\0o\0")                  # the only new section for this step
    assert step_key(s, "s").digest == h.hexdigest()


# ── a stamp carries its step key ─────────────────────────────────────

def _check(s, argv="true", outputs=(("ok.stamp", "ok.stamp"),), consumes=("a.c",)):
    s.engine.assert_("Step", id="s", tool="true", argv=argv)
    for name, path in outputs:
        s.engine.assert_("Output", name=name, step="s", pathname=path)
    for c in consumes:
        s.engine.assert_("Consumes", step="s", product=c)
    s.engine.assert_("Stamp", step="s")
    s.engine.pump()


def _staged(s, step="use"):
    from build_unit.effects import staged_inputs
    from pathlib import Path as _P
    return [name for _local, name in staged_inputs(s, step, _P("/root"))]


def test_only_an_input_from_the_consumers_own_slot_stays_put(s):
    """The staging selector: which of a remote step's inputs need copying.

    Three kinds arrive three ways and only one needs moving, so all three are
    put in front of it at once: a function that copied everything would fail,
    since copying a repo source over a synced checkout would overwrite what
    git put there.
    """
    # a repo source: no producing Output, so `git` already put it there
    s.engine.assert_("Consumes", step="use", product="a.c")
    # Built here, and it carries `Placement{target: "localhost"}`: `_place`
    # gives every step one and resolves an empty `require` to
    # `placement.LOCAL`, so this models what `_place` emits.
    s.engine.assert_("Step", id="local-gen", tool="true", argv="true")
    s.engine.assert_("Output", name="gen.tar", step="local-gen", pathname="out/gen.tar")
    s.engine.assert_("Product", name="gen.tar", pathname="out/gen.tar", digest="d1")
    s.engine.assert_("Placement", step="local-gen", target="localhost")
    s.engine.assert_("Consumes", step="use", product="gen.tar")
    # built on the FAR host: already at its pathname in that host's checkout
    s.engine.assert_("Step", id="far-gen", tool="true", argv="true")
    s.engine.assert_("Output", name="far.tar", step="far-gen", pathname="out/far.tar")
    s.engine.assert_("Product", name="far.tar", pathname="out/far.tar", digest="d2")
    s.engine.assert_("Placement", step="far-gen", target="host-arm64-linux")
    s.engine.assert_("Consumes", step="use", product="far.tar")
    # built on a third host
    s.engine.assert_("Step", id="third-gen", tool="true", argv="true")
    s.engine.assert_("Output", name="third.tar", step="third-gen", pathname="out/third.tar")
    s.engine.assert_("Product", name="third.tar", pathname="out/third.tar", digest="d3")
    s.engine.assert_("Placement", step="third-gen", target="host-arm64-darwin")
    s.engine.assert_("Consumes", step="use", product="third.tar")
    # scheduled on the consumer's host, but a CACHE HIT: it never ran this build,
    # so its bytes are on the coordinator and not in the consumer's slot
    s.engine.assert_("Step", id="cached-gen", tool="true", argv="true")
    s.engine.assert_("Output", name="cached.tar", step="cached-gen", pathname="out/cached.tar")
    s.engine.assert_("Product", name="cached.tar", pathname="out/cached.tar", digest="d4")
    s.engine.assert_("Placement", step="cached-gen", target="host-arm64-linux")
    s.engine.assert_("Consumes", step="use", product="cached.tar")
    s.engine.pump()
    # Where things ran this build: the consumer and far-gen in the consumer's
    # host's slot 1, third-gen on another host. local-gen and cached-gen ran in
    # no slot.
    s.slot_of["use"] = ("host-arm64-linux", 1)
    s.slot_of["far-gen"] = ("host-arm64-linux", 1)
    s.slot_of["third-gen"] = ("host-arm64-darwin", 1)

    assert _staged(s) == ["out/cached.tar", "out/gen.tar", "out/third.tar"], (
        "only a product that RAN in the consumer's own slot this build stays put; "
        "coordinator-built, third-host and cache-hit products are all copied")


def test_localhost_is_here_not_a_host(s):
    """A product built on the coordinator is staged, though its Placement
    names a target.

    `placement.LOCAL` is the string "localhost", a real target: the
    coordinator names itself in `build.ini`. So the question is
    `placement.is_local(target)`, not whether the target is empty.
    """
    s.engine.assert_("Step", id="here", tool="true", argv="true")
    s.engine.assert_("Output", name="here.tar", step="here", pathname="out/here.tar")
    s.engine.assert_("Product", name="here.tar", pathname="out/here.tar", digest="d")
    s.engine.assert_("Placement", step="here", target="localhost")
    s.engine.assert_("Consumes", step="use", product="here.tar")
    s.engine.pump()
    assert _staged(s) == ["out/here.tar"]


def test_a_step_with_nothing_built_here_stages_nothing(s):
    """A step consuming only repo sources and same-host products stages
    nothing."""
    s.engine.assert_("Consumes", step="use", product="a.c")
    s.engine.assert_("Consumes", step="use", product="b.c")
    s.engine.pump()
    assert _staged(s) == []


def test_the_staging_plan_is_ordered(s):
    """Sorted by pathname, for the reason every other section of the key is:
    a plan that depends on fact-assertion order makes two identical builds issue
    their copies differently, and the record shows it."""
    for n in ("z", "a", "m"):
        s.engine.assert_("Step", id=f"g-{n}", tool="true", argv="true")
        s.engine.assert_("Output", name=f"{n}.tar", step=f"g-{n}", pathname=f"out/{n}.tar")
        s.engine.assert_("Product", name=f"{n}.tar", pathname=f"out/{n}.tar", digest="d")
        s.engine.assert_("Consumes", step="use", product=f"{n}.tar")
    s.engine.pump()
    assert _staged(s) == ["out/a.tar", "out/m.tar", "out/z.tar"]


def test_a_stamp_contains_its_step_key(s, tmp_path):
    """Empty stamps would all have one digest. An aggregate folding its inputs'
    digests would fold the empty hash every time and its identity would record
    no evidence at all."""
    _check(s)
    key = step_key(s, "s").digest
    _run(s, "s", "true", key=key)
    assert (tmp_path / "ok.stamp").read_text().strip() == key
    assert _exit(s) == 0


def test_two_passing_runs_of_the_same_recipe_write_the_same_stamp(s, tmp_path):
    """A check that passes again over the same inputs writes the same stamp,
    so nothing downstream re-keys."""
    _check(s)
    key = step_key(s, "s").digest
    _run(s, "s", "true", key=key)
    first = hash_file(tmp_path / "ok.stamp")
    (tmp_path / "ok.stamp").unlink()
    _run(s, "s", "true", key=key)
    assert hash_file(tmp_path / "ok.stamp") == first


def test_a_stamp_changes_when_its_evidence_does(s, tmp_path):
    """An aggregate consuming this stamp sees a different digest when the
    check's inputs move, so it invalidates."""
    _check(s)
    _run(s, "s", "true", key=step_key(s, "s").digest)
    before = hash_file(tmp_path / "ok.stamp")
    s.engine.assert_("Product", name="a.c", pathname="src/a.c", digest="EDITED")
    s.engine.pump()
    (tmp_path / "ok.stamp").unlink()
    _run(s, "s", "true", key=step_key(s, "s").digest)
    assert hash_file(tmp_path / "ok.stamp") != before


# ── Env reaches the process ──────────────────────────────────────────

@pytest.mark.skipif(not shutil.which("printenv"), reason="no printenv")
def test_env_reaches_the_recipe(s, tmp_path):
    """There is no shell, so `FOO=bar cmd` is written as an `Env`."""
    s.engine.assert_("Step", id="s", tool="printenv",
                     argv="printenv DS_P6_PROBE")
    s.engine.assert_("Output", name="out", step="s", pathname="out")
    s.engine.assert_("Consumes", step="s", product="a.c")
    s.engine.assert_("Env", step="s", name="DS_P6_PROBE", val="a value with spaces")
    s.engine.assert_("Capture", step="s", stream="stdout", output="out")
    s.engine.pump()
    _run(s, "s", "printenv DS_P6_PROBE")
    assert (tmp_path / "out").read_text().strip() == "a value with spaces"


@pytest.mark.skipif(not shutil.which("printenv"), reason="no printenv")
def test_env_is_merged_over_the_environment_not_a_replacement(s, tmp_path):
    """A recipe still gets PATH: `Env` is merged over the harness's
    environment. The key folds what the graph declared, not what was
    exported."""
    s.engine.assert_("Step", id="s", tool="printenv", argv="printenv PATH")
    s.engine.assert_("Output", name="out", step="s", pathname="out")
    s.engine.assert_("Consumes", step="s", product="a.c")
    s.engine.assert_("Env", step="s", name="DS_P6_PROBE", val="x")
    s.engine.assert_("Capture", step="s", stream="stdout", output="out")
    s.engine.pump()
    _run(s, "s", "printenv PATH")
    assert (tmp_path / "out").read_text().strip()


# ── Capture redirects into a declared Output ─────────────────────────

@pytest.mark.skipif(not shutil.which("echo"), reason="no echo")
def test_captured_stdout_becomes_a_hashed_product(s, tmp_path):
    """Captured bytes are an ordinary declared Output: digested, cached and
    consumable like any artifact."""
    s.engine.assert_("Step", id="s", tool="echo", argv="echo hello")
    s.engine.assert_("Output", name="bench.txt", step="s", pathname="bench.txt")
    s.engine.assert_("Consumes", step="s", product="a.c")
    s.engine.assert_("Capture", step="s", stream="stdout", output="bench.txt")
    s.engine.pump()
    _run(s, "s", "echo hello")
    assert (tmp_path / "bench.txt").read_text() == "hello\n"
    out = s.tape["StepOutput"].one(name="bench.txt")
    assert out is not None and out.slots["digest"] == hash_file(tmp_path / "bench.txt")


def test_a_capture_naming_an_undeclared_output_fails_the_step(s):
    """Otherwise the bytes are written, never declared, never hashed, never a
    Product — and the step passes having produced nothing anyone can consume."""
    s.engine.assert_("Step", id="s", tool="true", argv="true")
    s.engine.assert_("Output", name="o", step="s", pathname="o")
    s.engine.assert_("Consumes", step="s", product="a.c")
    s.engine.assert_("Capture", step="s", stream="stdout", output="nowhere.txt")
    s.engine.pump()
    _run(s, "s", "true")
    assert _exit(s) != 0
    assert any("does not declare" in e for e in s.errors_out), s.errors_out


@pytest.mark.skipif(not shutil.which("echo"), reason="no echo")
def test_a_stamp_step_does_not_clobber_what_it_captured(s, tmp_path):
    """A stamp step does not overwrite a captured output, as it does not a
    Report: the runner wrote it."""
    s.engine.assert_("Step", id="s", tool="echo", argv="echo measured")
    s.engine.assert_("Output", name="ok.stamp", step="s", pathname="ok.stamp")
    s.engine.assert_("Output", name="bench.txt", step="s", pathname="bench.txt")
    s.engine.assert_("Consumes", step="s", product="a.c")
    s.engine.assert_("Capture", step="s", stream="stdout", output="bench.txt")
    s.engine.assert_("Stamp", step="s")
    s.engine.pump()
    _run(s, "s", "echo measured", key="thekey")
    assert (tmp_path / "bench.txt").read_text() == "measured\n"
    assert (tmp_path / "ok.stamp").read_text().strip() == "thekey"


# ── Materialized: the record gets the command that ran ──────────────

def _fanin(s, argv):
    s.engine.assert_("Step", id="s", tool="cc", argv=argv)
    s.engine.assert_("Output", name="all.o", step="s", pathname="out/all.o")
    s.engine.assert_("Consumes", step="s", product="a.c")
    s.engine.assert_("Consumes", step="s", product="b.c")
    s.engine.pump()


def test_inputs_expands_to_sorted_pathnames(s):
    _fanin(s, "ld -r -o all.o {inputs}")
    assert materialize("ld -r -o all.o {inputs}", s, "s") == \
        "ld -r -o all.o src/a.c src/b.c"


def test_inputs_names_expands_to_product_names(s):
    """A Product's NAME is the handle the graph wires by; its pathname is where
    the bytes are. The two differ the moment a step writes somewhere other than
    its own name, so the vocabulary distinguishes them."""
    _fanin(s, "x {inputs:names}")
    assert materialize("x {inputs:names}", s, "s") == "x a.c b.c"


def test_the_longer_token_is_matched_first(s):
    """`{inputs}` is a prefix of `{inputs:names}`. Matched the wrong way round,
    the expansion leaves a stray `:names}` in the command line."""
    _fanin(s, "x {inputs:names}")
    assert ":names}" not in materialize("x {inputs:names}", s, "s")


def test_objs_still_works_as_the_deprecated_alias(s):
    """`{objs}` expands as `{inputs:names}` does."""
    _fanin(s, "x {objs}")
    assert materialize("x {objs}", s, "s") == "x a.c b.c"


def test_outputs_expands_to_declared_output_pathnames(s):
    _fanin(s, "x {outputs}")
    assert materialize("x {outputs}", s, "s") == "x out/all.o"


def test_an_argv_with_no_token_is_returned_verbatim(s):
    _fanin(s, "cc -c a.c")
    assert materialize("cc -c a.c", s, "s") == "cc -c a.c"


def test_the_record_carries_the_expanded_command(s, tmp_path):
    """The .buildstate carries the command that ran, `{inputs}` expanded, not
    `ld -r -o all.o {inputs}`."""
    (tmp_path / "src").mkdir()
    _fanin(s, "true {inputs}")
    _run(s, "s", "true {inputs}")
    m = s.tape["Materialized"].one(step="s")
    assert m is not None and m.slots["argv"] == "true src/a.c src/b.c"


def test_materialized_is_asserted_even_when_the_step_fails(s):
    """At dispatch, not on success: a build that dies mid-step still has to
    account for what it was doing."""
    _fanin(s, "false")
    _run(s, "s", "false")
    assert s.tape["Materialized"].one(step="s") is not None
    assert _exit(s) != 0


# ── {tool}: a step's binary, addressed once ─────────────────────

def test_tool_expands_to_a_runnable_path(s):
    """A run step names its binary twice — `tool:` for the dependency edge and
    `./name` in the argv — and the second copy is a literal path nothing can
    follow. `{tool}` removes the copy."""
    s.engine.assert_("Product", name="test_x", pathname="test_x", digest="d")
    s.engine.assert_("Step", id="s", tool="test_x", argv="{tool}")
    s.engine.assert_("Output", name="o", step="s", pathname="o")
    s.engine.pump()
    assert materialize("{tool}", s, "s") == "./test_x"


def test_a_bare_tool_gets_a_leading_dot_slash(s):
    """exec searches PATH for a bare name, so `test_cache` would run some other
    binary — or nothing — rather than the one in the working directory that the
    build just produced and hashed."""
    s.engine.assert_("Product", name="t", pathname="t", digest="d")
    s.engine.assert_("Step", id="s", tool="t", argv="{tool}")
    s.engine.pump()
    assert materialize("{tool}", s, "s").startswith("./")


def test_a_tool_with_a_path_is_left_alone(s):
    """A system tool resolves to an absolute path and must not be mangled."""
    s.engine.assert_("Product", name="cc", pathname="/usr/bin/cc", digest="d")
    s.engine.assert_("Step", id="s", tool="cc", argv="{tool} -c")
    s.engine.pump()
    assert materialize("{tool} -c", s, "s") == "/usr/bin/cc -c"


# ── Workdir: one graph, several directories ─────────────────────

def test_a_step_runs_where_its_workdir_says(s, tmp_path):
    """`Workdir` lets one graph span two directories: an archive and the tests
    that link it, with Consumes edges between them."""
    (tmp_path / "sub").mkdir()
    s.engine.assert_("Step", id="s", tool="sh", argv="sh -c pwd>where")
    s.engine.assert_("Output", name="w", step="s", pathname="sub/where")
    s.engine.assert_("Consumes", step="s", product="a.c")
    s.engine.assert_("Workdir", step="s", dir="sub")
    s.engine.pump()
    _run(s, "s", "sh -c pwd>where")
    assert (tmp_path / "sub" / "where").read_text().strip().endswith("/sub")


def test_tokens_expand_relative_to_the_workdir(s):
    """Pathnames stay ROOT-relative because a Product is global — but a recipe
    is not, and one running in `src/libds` needs `libds.a`, not
    `src/libds/libds.a`. That is what lets a graph be mounted elsewhere without
    touching a single recipe."""
    s.engine.assert_("Step", id="s", tool="cc", argv="{outputs}")
    s.engine.assert_("Output", name="o", step="s", pathname="src/libds/libds.a")
    s.engine.assert_("Workdir", step="s", dir="src/libds")
    s.engine.pump()
    assert materialize("{outputs}", s, "s") == "libds.a"


def test_an_input_above_the_workdir_gets_a_relative_climb(s):
    """`relpath`, not a prefix strip: an input can live above the step's own
    directory and `../../include/libds.h` is the right answer there."""
    s.engine.assert_("Product", name="h", pathname="include/libds.h", digest="d")
    s.engine.assert_("Step", id="s", tool="cc", argv="{inputs}")
    s.engine.assert_("Output", name="o", step="s", pathname="src/libds/a.o")
    s.engine.assert_("Consumes", step="s", product="h")
    s.engine.assert_("Workdir", step="s", dir="src/libds")
    s.engine.pump()
    assert materialize("{inputs}", s, "s") == "../../include/libds.h"


def test_the_workdir_rides_in_the_step_key(s):
    """The same `cc -c -o x.o x.c` in two directories compiles two different
    files, so they must not share a cache entry."""
    s.engine.assert_("Step", id="s", tool="cc", argv="cc -c")
    s.engine.assert_("Output", name="o", step="s", pathname="o")
    s.engine.assert_("Consumes", step="s", product="a.c")
    s.engine.pump()
    at_root = step_key(s, "s").digest
    s.engine.assert_("Workdir", step="s", dir="sub")
    s.engine.pump()
    assert step_key(s, "s").digest != at_root


# ── the image rides in the step key ─────────────────────────────────────────

def test_the_image_rides_in_the_step_key(s, monkeypatch):
    """Two images running one recipe are two different steps.

    The toolchain signature in the key is the machine that ran it; the image
    is the declared environment. The same recipe in two images is two keys, so
    a shared cache never answers one image's question with the other's
    result.
    """
    s.engine.assert_("Step", id="s", tool="cc", argv="cc -c")
    s.engine.assert_("Output", name="o", step="s", pathname="o")
    s.engine.assert_("Consumes", step="s", product="a.c")
    s.engine.pump()

    monkeypatch.delenv("DS_IMAGE", raising=False)
    unknown = step_key(s, "s").digest

    monkeypatch.setenv("DS_IMAGE", "ds-spec:abc123")
    spec = step_key(s, "s").digest
    monkeypatch.setenv("DS_IMAGE", "ds-test:def456")
    test = step_key(s, "s").digest

    assert spec != test, "two images must not share a cache entry"
    assert spec != unknown and test != unknown, \
        "a named image must not key like an unnamed one"


def test_no_image_keys_exactly_as_before(s, monkeypatch):
    """Omitted when absent, so a local build is untouched by this existing.

    The section is empty outside a scaffold-launched container, and an empty
    section contributes nothing, as `env`, `cap` and `var` do not.
    """
    s.engine.assert_("Step", id="s", tool="cc", argv="cc -c")
    s.engine.assert_("Output", name="o", step="s", pathname="o")
    s.engine.assert_("Consumes", step="s", product="a.c")
    s.engine.pump()

    monkeypatch.delenv("DS_IMAGE", raising=False)
    absent = step_key(s, "s").digest
    monkeypatch.setenv("DS_IMAGE", "")
    assert step_key(s, "s").digest == absent, \
        "an empty DS_IMAGE must be the same as none at all"




# ── the key's composition is accounted for, not just its digest ───

def test_every_key_section_is_accounted_for(s, monkeypatch):
    """Every key section is in the key's account.

    step_key folds from the list it also returns, so the hash cannot contain a
    section the account does not show. The cache.key handler turns that list
    into KeyPart facts; this pins the list itself.
    """
    monkeypatch.delenv("DS_IMAGE", raising=False)
    s.engine.assert_("Step", id="s", tool="cc", argv="cc -c a.c")
    s.engine.assert_("Output", name="o", step="s", pathname="o")
    s.engine.assert_("Consumes", step="s", product="a.c")
    s.engine.pump()

    parts = dict(step_key(s, "s").parts)
    # All twelve, in fold order, every time, the empty ones included: an
    # omitted section is distinguishable from one nobody consulted.
    #
    # `sig` is empty for this step (nothing here emits `Verify`), and `place`
    # is empty for this step, which requires nothing. Both are listed.
    assert [k for k, _ in step_key(s, "s").parts] == [
        "argv", "tool", "in", "tc", "env", "cap", "var", "img", "place", "wd",
        "out", "sig"]

    import hashlib
    empty = hashlib.sha256(b"").hexdigest()
    assert parts["env"] == empty and parts["cap"] == empty, parts
    assert parts["place"] == empty, "a step requiring nothing folds no placement"
    assert parts["out"] != empty, "out is never omitted, even when empty"


def test_a_changed_section_is_named_by_the_account(s, monkeypatch):
    """The diagnostic a key alone can never give: WHICH section moved.

    A key is one number, so a warm build that unexpectedly recompiles can only
    say "something changed". Diffing the account names the section.
    """
    monkeypatch.delenv("DS_IMAGE", raising=False)
    s.engine.assert_("Step", id="s", tool="cc", argv="cc -c a.c")
    s.engine.assert_("Output", name="o", step="s", pathname="o")
    s.engine.assert_("Consumes", step="s", product="a.c")
    s.engine.pump()
    before = dict(step_key(s, "s").parts)

    s.engine.assert_("Env", step="s", name="CC", val="clang")
    s.engine.pump()
    after = dict(step_key(s, "s").parts)

    moved = {k for k in before if before[k] != after[k]}
    assert moved == {"env"}, f"expected only env to move, got {moved}"
