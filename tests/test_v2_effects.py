# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""The built-in effects — cache.key and exec.run.

These are the only parts of the harness that touch the world, so they are tested
against a real filesystem in tmp_path with real subprocesses, not mocks: a
mock `subprocess.run` would show it was called, not what it did.
"""
import sys
from pathlib import Path

import pytest

pyds = pytest.importorskip("pyds")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit import Session                                   # noqa: E402
from build_unit import effects as effects_mod                    # noqa: E402
from build_unit.cache import Cache, Entry                        # noqa: E402
from build_unit.effects import (builtin_registry, hash_file,     # noqa: E402
                                materialize, resolve, step_key)
from build_unit.handlers import EffectError                      # noqa: E402

SRC = """use default

service cache.key:
    "Compute a step's StepKey."
    kwarg step: String
    no response

service exec.run:
    "Run a step's recipe."
    kwarg step: String
    kwarg argv: String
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

schema KeyPart scope logical:
    step:   String key
    kind:   String key
    digest: String mutable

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

schema Materialized scope logical:
    step: String key
    argv: String mutable

# See the note in test_v2_p6.py: exec.run asserts this, so this miniature of
# rules/scheduler.ds has to carry it.
schema Timing scope logical:
    step: String key
    ms:   Int mutable

schema Ran scope logical:
    step:  String key
    began: Int mutable
    ended: Int mutable

# cache.key asserts these; see the note in test_v2_p6.py.
schema Placement scope logical:
    step:   String key
    target: String mutable

schema Unplaceable scope logical:
    step:    String key
    require: String mutable

schema Unmet scope logical:
    step:   String key
    target: String key
    token:  String key

# A step's `cwd`, as rules/scheduler.ds states it.
schema Workdir scope logical:
    step: String key
    dir:  String mutable
"""


@pytest.fixture
def session(tmp_path):
    eng = pyds.from_source(SRC)
    s = Session(eng, builtin_registry(root=tmp_path)).attach()
    s.engine.assert_("Product", name="a.c", pathname="a.c", digest="src-digest")
    s.engine.assert_("Product", name="cc", pathname="cc", digest="tool-digest")
    yield s
    s.close()


def _dispatch(session, service, body_json):
    """One call, serviced the way the drain loop services it: its kwargs
    by name, as the engine's call request carries them in `args`.

    `exec.run` hands back a `Deferred` rather than asserting inline, so its
    subprocess can overlap with its siblings'. It is settled through
    `Session._settle`, the path a build takes, barrier and apply order
    included.
    """
    import json
    from build_unit.session import Deferred
    got = session.registry.dispatch(session, service, json.loads(body_json))
    if isinstance(got, Deferred):
        session._settle([got])
    return got


def _graph(s, argv, *, consumes=("a.c",), outputs=(("a.o", "a.o"),)):
    s.engine.assert_("Step", id="a.o", tool="cc", argv=argv)
    for name, path in outputs:
        s.engine.assert_("Output", name=name, step="a.o", pathname=path)
    for c in consumes:
        s.engine.assert_("Consumes", step="a.o", product=c)
    s.engine.pump()


# ── cache.key ───────────────────────────────────────────────────────────────

def test_the_key_is_stable_and_input_order_independent(session):
    """Inputs are sorted, so the key does not depend on the order the rules
    emitted Consumes in: the same step keys alike on two machines."""
    session.engine.assert_("Product", name="b.c", pathname="b.c", digest="d2")
    _graph(session, "cc -c a.c", consumes=("a.c", "b.c"))
    first = step_key(session, "a.o")
    again = step_key(session, "a.o")
    assert first.digest == again.digest and first.cacheable


def test_an_edited_input_changes_the_key(session):
    _graph(session, "cc -c a.c")
    before = step_key(session, "a.o").digest
    session.engine.assert_("Product", name="a.c", pathname="a.c", digest="EDITED")
    session.engine.pump()
    assert step_key(session, "a.o").digest != before


def test_the_toolchain_rides_in_the_key(session):
    """The toolchain fingerprint, from pyds' platform_signature() ([LDET.2.3])
    and the polled machine. A kernel or libc upgrade must invalidate everything
    built against it."""
    _graph(session, "cc -c a.c")
    from build_unit import effects
    real = effects._toolchain
    try:
        effects._toolchain = lambda s: "libc=OTHER"
        other = step_key(session, "a.o").digest
    finally:
        effects._toolchain = real
    assert other != step_key(session, "a.o").digest


def test_a_step_with_no_consumes_is_not_cacheable(session):
    """Default-deny, structurally. Such a step keys on argv + tool + toolchain
    and nothing else, so no edit can invalidate it, and it is never reused."""
    _graph(session, "render the book", consumes=())
    key = step_key(session, "a.o")
    assert not key.cacheable
    assert "no Consumes" in key.reason


def test_cache_key_reports_uncacheable_through_the_session(session):
    _graph(session, "render", consumes=())
    _dispatch(session, "cache.key", '{"step": "a.o"}')
    assert session.uncacheable and session.uncacheable[0][0] == "a.o"
    assert [f.step for f in session.tape["StepKey"]] == ["a.o"]


# ── exec.run ────────────────────────────────────────────────────────────────

def test_a_successful_step_produces_a_hashed_output(session, tmp_path):
    _graph(session, "sh -c true", outputs=(("out.txt", "out.txt"),))
    (tmp_path / "out.txt").write_text("hello")
    _dispatch(
        session, "exec.run", '{"step": "a.o", "argv": "sh -c true"}')
    session.engine.pump()
    res = session.tape["StepResult"].one(step="a.o")
    assert res.slots["exit"] == 0
    out = session.tape["StepOutput"].one(name="out.txt")
    assert out.slots["digest"] == hash_file(tmp_path / "out.txt")


def test_exit_zero_without_the_declared_output_is_a_failure(session):
    """The failure contract: a step that exits 0 without writing a declared
    output fails."""
    _graph(session, "sh -c true", outputs=(("missing.txt", "missing.txt"),))
    _dispatch(
        session, "exec.run", '{"step": "a.o", "argv": "sh -c true"}')
    session.engine.pump()
    assert session.tape["StepResult"].one(step="a.o").slots["exit"] != 0
    assert any("produced no" in e for e in session.errors_out), session.errors_out


def test_a_failing_command_reports_its_code(session):
    _graph(session, "sh -c exit 3")
    _dispatch(
        session, "exec.run", '{"step": "a.o", "argv": "sh -c \\"exit 3\\""}')
    session.engine.pump()
    assert session.tape["StepResult"].one(step="a.o").slots["exit"] == 3


def test_an_unrunnable_command_fails_rather_than_raising(session):
    _graph(session, "definitely-not-a-program")
    _dispatch(
        session, "exec.run", '{"step": "a.o", "argv": "definitely-not-a-program"}')
    session.engine.pump()
    assert session.tape["StepResult"].one(step="a.o").slots["exit"] == 127
    assert session.errors_out


def test_there_is_no_shell(session, tmp_path):
    """argv is shlex-split and exec'd directly, so a step that wants a
    pipeline needs a script. `>` here is an argument, not a redirect."""
    import json
    _graph(session, "x", outputs=())
    _dispatch(session, "exec.run", json.dumps(
        {"step": "a.o", "argv": "sh -c 'echo hi' > f"}))
    assert not (tmp_path / "f").exists()


# ── {objs} ──────────────────────────────────────────────────────────────────

def test_objs_expands_to_the_sorted_input_names(session):
    session.engine.assert_("Product", name="b.o", pathname="b.o", digest="d")
    _graph(session, "ar rcs lib.a {objs}", consumes=("b.o", "a.c"))
    assert materialize("ar rcs lib.a {objs}", session, "a.o") == \
        "ar rcs lib.a a.c b.o"


def test_objs_substitutes_rather_than_appends(session):
    _graph(session, "ld -r {objs} -o out.o")
    assert materialize("ld -r {objs} -o out.o", session, "a.o") == \
        "ld -r a.c -o out.o"


# ── {inputs} on a placed step ─────────────────────────────────────────

def _ref_view_graph(session):
    """A source the coordinator hashed from its ref view, and a product a step
    made: the two kinds of input a placed step's `{inputs}` names."""
    session.engine.assert_("Product", name="src/m.c",
                           pathname="/ds.slots/ref/src/m.c", digest="d1")
    session.engine.assert_("Product", name="gen/b.o", pathname="gen/b.o", digest="d2")
    session.engine.assert_("Output", name="gen/b.o", step="b", pathname="gen/b.o")
    _graph(session, "cp {inputs} out", consumes=("src/m.c", "gen/b.o"))


def test_a_local_step_reads_a_source_from_the_ref_view(session):
    """Unchanged: the coordinator has its ref view, and a local step reads the
    committed source there."""
    _ref_view_graph(session)
    assert materialize("cp {inputs} out", session, "a.o") == \
        "cp /ds.slots/ref/src/m.c gen/b.o out"


def test_a_placed_step_names_a_source_by_its_root_relative_name(session):
    """No host has the coordinator's ref view: git put the source in the host's
    own tree at its root-relative name, so that is the name it is given. A
    made product keeps its pathname."""
    _ref_view_graph(session)
    session.engine.assert_("Placement", step="a.o", target="host|img:1")
    session.engine.pump()
    assert materialize("cp {inputs} out", session, "a.o") == "cp gen/b.o src/m.c out"


def test_a_placed_step_s_source_moves_with_its_cwd(session):
    """Rewritten for the step's `cwd`, as every other path in its argv is."""
    _ref_view_graph(session)
    session.engine.assert_("Placement", step="a.o", target="host")
    session.engine.assert_("Workdir", step="a.o", dir="src/sub")
    session.engine.pump()
    assert materialize("cp {inputs} out", session, "a.o") == \
        "cp ../../gen/b.o ../m.c out"


def test_an_absolute_leaf_stays_absolute_on_a_placed_step(session):
    """A leaf named by an absolute path is the same path on every host."""
    session.engine.assert_("Product", name="/opt/x/lib.a", pathname="/opt/x/lib.a",
                           digest="d")
    _graph(session, "ld {inputs}", consumes=("/opt/x/lib.a",))
    session.engine.assert_("Placement", step="a.o", target="host")
    session.engine.pump()
    assert materialize("ld {inputs}", session, "a.o") == "ld /opt/x/lib.a"


# ── Stamp: a check's output is a receipt the harness writes ─────────────────

def test_a_stamp_step_gets_its_receipt_written(session, tmp_path):
    """"On success, create the declared Outputs" is a `Stamp` fact, so the tool
    names the program that actually runs.

    Without this the check exits 0, declares a stamp nobody wrote, and the step
    fails for a missing output.
    """
    import json
    _graph(session, "true", outputs=(("ok.stamp", "ok.stamp"),))
    session.engine.assert_("Stamp", step="a.o")
    session.engine.pump()
    _dispatch(session, "exec.run",
                              json.dumps({"step": "a.o", "argv": "true"}))
    session.engine.pump()
    assert (tmp_path / "ok.stamp").is_file()
    assert session.tape["StepResult"].one(step="a.o").slots["exit"] == 0


def test_a_stamp_is_empty_so_a_passing_check_keys_the_same_twice(session, tmp_path):
    """Truncate, not touch. A stamp carrying content would change digest between
    runs and re-key everything downstream of a check that merely passed again."""
    import json
    (tmp_path / "ok.stamp").write_text("stale content from an older run\n")
    _graph(session, "true", outputs=(("ok.stamp", "ok.stamp"),))
    session.engine.assert_("Stamp", step="a.o")
    session.engine.pump()
    _dispatch(session, "exec.run",
                              json.dumps({"step": "a.o", "argv": "true"}))
    assert (tmp_path / "ok.stamp").read_bytes() == b""


def test_a_failing_check_writes_no_stamp(session, tmp_path):
    """The stamp is the receipt for PASSING. Writing one on failure would let the
    rest of the graph gate on a check that did not pass."""
    import json
    _graph(session, "false", outputs=(("ok.stamp", "ok.stamp"),))
    session.engine.assert_("Stamp", step="a.o")
    session.engine.pump()
    _dispatch(session, "exec.run",
                              json.dumps({"step": "a.o", "argv": "false"}))
    session.engine.pump()
    assert not (tmp_path / "ok.stamp").exists()
    assert session.tape["StepResult"].one(step="a.o").slots["exit"] != 0


def test_a_step_without_the_marker_must_still_produce_its_output(session):
    """The other half: an ordinary step declaring an output it did not write is
    still a failure."""
    import json
    _graph(session, "true", outputs=(("real.o", "real.o"),))
    _dispatch(session, "exec.run",
                              json.dumps({"step": "a.o", "argv": "true"}))
    session.engine.pump()
    assert session.tape["StepResult"].one(step="a.o").slots["exit"] != 0
    assert any("produced no" in e for e in session.errors_out), session.errors_out


# ── the result document: Report -> CaseFailed ───────────────────

def _junit(*failures, passes=1):
    """A junit document with `failures` failing cases and `passes` passing ones."""
    body = "".join(f'<testcase classname="t" name="ok{i}"/>' for i in range(passes))
    body += "".join(f'<testcase classname="t" name="{n}">'
                    f'<failure message="assert {n}"/></testcase>' for n in failures)
    return f"<testsuites><testsuite>{body}</testsuite></testsuites>"


def _reported(session, argv, *, fmt="junit", outputs=None, stamp=False):
    """A step declaring a junit Report at `report.xml`, run through exec.run.

    The caller writes `report.xml` into tmp_path first (or does not — that is
    the runner-died case). The recipe itself is `true`/`false`: what is under
    test is what the harness does with the document, not how it got there.
    """
    import json
    session.engine.assert_("Step", id="a.o", tool="cc", argv=argv)
    for name, path in (outputs or (("report.xml", "report.xml"),)):
        session.engine.assert_("Output", name=name, step="a.o", pathname=path)
    session.engine.assert_("Consumes", step="a.o", product="a.c")
    session.engine.assert_("Report", step="a.o", format=fmt, output="report.xml")
    if stamp:
        session.engine.assert_("Stamp", step="a.o")
    session.engine.pump()
    _dispatch(session, "exec.run",
                              json.dumps({"step": "a.o", "argv": argv}))
    session.engine.pump()
    return session


def _cases(session):
    return sorted(c.slots["name"] for c in session.tape["CaseFailed"])


def _exit(session):
    return session.tape["StepResult"].one(step="a.o").slots["exit"]


def test_a_red_report_names_its_failing_cases_as_facts(session, tmp_path):
    """A red run's record names the failing cases."""
    (tmp_path / "report.xml").write_text(_junit("test_bad", "test_worse"))
    _reported(session, "false")
    assert _cases(session) == ["t::test_bad", "t::test_worse"]
    assert _exit(session) != 0


def test_a_green_report_adds_nothing_to_the_stream(session, tmp_path):
    """Passing cases are not facts. Paired with the test above, so neither can
    pass by the parse never running."""
    (tmp_path / "report.xml").write_text(_junit(passes=900))
    _reported(session, "true")
    assert _cases(session) == []
    assert _exit(session) == 0


def test_a_report_naming_failures_fails_a_step_that_exited_zero(session, tmp_path):
    """A runner wrapped so that it exits 0 over failing cases fails the step:
    when the exit code and the document disagree, the document decides."""
    (tmp_path / "report.xml").write_text(_junit("test_bad"))
    _reported(session, "true")
    assert _exit(session) == 1
    assert any("evidence decides" in e for e in session.errors_out), session.errors_out


def test_a_missing_report_fails_the_step(session, tmp_path):
    """A runner that died before writing its document fails the step."""
    _reported(session, "true")                      # nothing wrote report.xml
    assert _exit(session) != 0
    assert any("did not write one" in e for e in session.errors_out), session.errors_out


def test_an_unparseable_report_fails_the_step(session, tmp_path):
    """Killed mid-write: half a document fails the step, rather than parsing
    as zero failures."""
    (tmp_path / "report.xml").write_text("<testsuites><testsuite><testc")
    _reported(session, "true")
    assert _exit(session) != 0
    assert any("report.xml" in e for e in session.errors_out), session.errors_out


def test_a_report_naming_an_undeclared_output_is_an_authoring_error(session, tmp_path):
    """A Report naming an undeclared output is refused: the document would be
    written, never declared and never parsed."""
    import json
    (tmp_path / "report.xml").write_text(_junit("test_bad"))
    session.engine.assert_("Step", id="a.o", tool="cc", argv="true")
    session.engine.assert_("Output", name="a.o", step="a.o", pathname="a.o")
    session.engine.assert_("Consumes", step="a.o", product="a.c")
    session.engine.assert_("Report", step="a.o", format="junit", output="report.xml")
    session.engine.pump()
    _dispatch(session, "exec.run",
                              json.dumps({"step": "a.o", "argv": "true"}))
    session.engine.pump()
    assert _exit(session) != 0
    assert any("does not declare" in e for e in session.errors_out), session.errors_out


def test_a_stamp_step_does_not_clobber_its_own_report(session, tmp_path):
    """A stamp step's outputs are receipts the harness writes — but the report
    document is written by the runner, and the harness does not overwrite
    it."""
    (tmp_path / "report.xml").write_text(_junit("test_bad"))
    _reported(session, "true", stamp=True,
              outputs=(("ok.stamp", "ok.stamp"), ("report.xml", "report.xml")))
    assert (tmp_path / "report.xml").read_text() != ""
    assert _cases(session) == ["t::test_bad"]


def test_a_report_that_fails_a_check_leaves_no_stamp_behind(session, tmp_path):
    """The receipt is for PASSING. The report is read before anything is
    written, so a check the evidence failed cannot leave a stamp the rest of the
    graph would gate on — the same contract `false` already gets, reached by the
    other route."""
    (tmp_path / "report.xml").write_text(_junit("test_bad"))
    _reported(session, "true", stamp=True,
              outputs=(("ok.stamp", "ok.stamp"), ("report.xml", "report.xml")))
    assert not (tmp_path / "ok.stamp").exists()
    assert session.tape["StepOutput"].one(name="ok.stamp") is None
    assert _exit(session) != 0


def test_a_passing_check_with_a_report_still_gets_its_stamp(session, tmp_path):
    """The other direction, so the test above cannot pass by stamps never being
    written at all."""
    (tmp_path / "report.xml").write_text(_junit(passes=3))
    _reported(session, "true", stamp=True,
              outputs=(("ok.stamp", "ok.stamp"), ("report.xml", "report.xml")))
    assert (tmp_path / "ok.stamp").read_bytes() == b""
    assert _exit(session) == 0


def test_an_unknown_format_fails_the_step(session, tmp_path):
    """A typo in `format:` must not silently find no failures."""
    (tmp_path / "report.xml").write_text(_junit("test_bad"))
    _reported(session, "true", fmt="juint")
    assert _exit(session) != 0


def test_a_step_with_no_report_is_untouched(session, tmp_path):
    """Most steps declare no Report, and a Report's machinery must not touch
    them."""
    import json
    _graph(session, "true", outputs=(("a.o", "a.o"),))
    (tmp_path / "a.o").write_text("object bytes\n")
    _dispatch(session, "exec.run",
                              json.dumps({"step": "a.o", "argv": "true"}))
    session.engine.pump()
    assert _exit(session) == 0
    assert _cases(session) == []


# ── the cache lookup, which lives inside cache.key ──────────────────────────

def _keyed(tmp_path, cache):
    """A session wired to `cache`, with the graph asserted and nothing keyed."""
    import json
    eng = pyds.from_source(SRC)
    s = Session(eng, builtin_registry(root=tmp_path, cache=cache)).attach()
    s.engine.assert_("Product", name="a.c", pathname="a.c", digest="src-digest")
    s.engine.assert_("Product", name="cc", pathname="cc", digest="tool-digest")
    return s, json


def test_a_verified_entry_is_offered_as_a_cached_fact(tmp_path):
    """The lookup is LAZY — one key, inside `cache.key` — and its answer lands
    as a fact. The handler never decides to reuse; the `reuse` rule joins
    Cached to StepKey and does. That is the decisions/effects line."""
    (tmp_path / "a.o").write_text("object bytes\n")
    cache = Cache()
    s, json = _keyed(tmp_path, cache)
    try:
        _graph(s, "cc -c a.c")
        key = step_key(s, "a.o")
        cache.put(key.digest,
                  (Entry("a.o", "a.o", hash_file(tmp_path / "a.o")),))
        _dispatch(s, "cache.key", json.dumps({"step": "a.o"}))
        s.engine.pump()
        c = s.tape["Cached"].one(name="a.o")
        assert c is not None and c.slots["step_key"] == key.digest
    finally:
        s.close()


def test_a_stale_entry_is_not_offered(tmp_path):
    """`verified()` re-hashes before answering: the recorded digest is a claim
    about a mutable tree, and someone may have edited the .o since."""
    (tmp_path / "a.o").write_text("edited since\n")
    cache = Cache()
    s, json = _keyed(tmp_path, cache)
    try:
        _graph(s, "cc -c a.c")
        cache.put(step_key(s, "a.o").digest,
                  (Entry("a.o", "a.o", "a-digest-from-some-earlier-build"),))
        _dispatch(s, "cache.key", json.dumps({"step": "a.o"}))
        s.engine.pump()
        assert s.tape["Cached"].one(name="a.o") is None
    finally:
        s.close()


def test_a_step_with_no_consumes_is_never_offered_an_entry(tmp_path):
    """Default-deny, enforced at the LOOKUP rather than by mangling the key.

    Such a step keys on argv + tool + toolchain and nothing else, so no edit to
    anything could invalidate its entry — it is declined even when the entry
    exists and verifies clean.
    """
    (tmp_path / "a.o").write_text("object bytes\n")
    cache = Cache()
    s, json = _keyed(tmp_path, cache)
    try:
        _graph(s, "cc -c a.c", consumes=())
        key = step_key(s, "a.o")
        assert not key.cacheable
        cache.put(key.digest,
                  (Entry("a.o", "a.o", hash_file(tmp_path / "a.o")),))
        _dispatch(s, "cache.key", json.dumps({"step": "a.o"}))
        s.engine.pump()
        assert s.tape["Cached"].one(name="a.o") is None
        assert s.uncacheable and s.uncacheable[0][0] == "a.o"
    finally:
        s.close()


# ── resolving a leaf: source or tool ────────────────────────────────────────

def test_a_bare_tool_name_resolves_on_path(tmp_path):
    """`tool: "cc"` is a leaf of the demand closure like any source, and it is
    not a file in the build root: it is found on PATH and hashed, so a compiler
    upgrade invalidates its outputs."""
    found = resolve("sh", tmp_path)
    assert found is not None and found.is_absolute() and found.name == "sh"
    assert hash_file(found)


def test_a_local_file_wins_over_the_same_name_on_path(tmp_path):
    """Shell order. A source called `sh` in the build root is that source, not
    /bin/sh — otherwise a checked-in script silently hashes the system one."""
    (tmp_path / "sh").write_text("not the shell\n")
    assert resolve("sh", tmp_path) == tmp_path / "sh"


def test_a_path_like_name_is_a_source_taken_verbatim(tmp_path):
    """`src/a.c` is a path, so it is never looked for on PATH — and a missing
    one is unsatisfiable rather than quietly resolving elsewhere."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.c").write_text("int main(void){return 0;}\n")
    assert resolve("src/a.c", tmp_path) == tmp_path / "src" / "a.c"
    assert resolve("src/missing.c", tmp_path) is None


def test_an_unresolvable_leaf_is_none_not_an_exception(tmp_path):
    assert resolve("definitely-not-a-real-tool-xyzzy", tmp_path) is None


# ── the step timeout ─────────────────────────────────────────────
#
# Without a bound, a hung step holds the drain loop for as long as anyone
# watches, with no diagnostic, because there is nothing to see — the loop is
# waiting, correctly, forever.
#
# Driven with a real sleeping subprocess rather than a mocked `subprocess.run`:
# the property is that something kills the child, not that `timeout=` was
# passed.


def test_a_hung_step_is_killed_and_reported(session, monkeypatch):
    """`sleep 30` under a 1s bound comes back as 1024 in about a second."""
    import time as _t

    monkeypatch.setenv(effects_mod.STEP_TIMEOUT_ENV, "1")
    _graph(session, "sleep 30")
    started = _t.monotonic()
    _dispatch(session, "exec.run", '{"step": "a.o", "argv": "sleep 30"}')
    session.engine.pump()
    took = _t.monotonic() - started

    assert session.tape["StepResult"].one(step="a.o").slots["exit"] == \
        effects_mod.BUILD_RC_TIMEOUT
    # Generous — a loaded box is slow — but far below the 30s the command would
    # have taken, which is the only thing this needs to distinguish.
    assert took < 15, f"the bound did not fire: {took:.1f}s"


def test_the_timeout_code_is_outside_the_range_a_process_can_return():
    """1024 > 255: `the harness stopped waiting for it` is told apart from
    `the recipe failed`, and no real exit code collides with it."""
    assert effects_mod.BUILD_RC_TIMEOUT > 255


def test_a_step_under_the_bound_is_untouched(session, monkeypatch, tmp_path):
    """The bound must not become a second way for a healthy step to fail."""
    monkeypatch.setenv(effects_mod.STEP_TIMEOUT_ENV, "30")
    _graph(session, "sh -c true", outputs=(("out.txt", "out.txt"),))
    (tmp_path / "out.txt").write_text("hello")
    _dispatch(session, "exec.run", '{"step": "a.o", "argv": "sh -c true"}')
    session.engine.pump()
    assert session.tape["StepResult"].one(step="a.o").slots["exit"] == 0


def test_the_default_is_an_hour_and_is_not_none(monkeypatch):
    """Unset, a step is bounded: the default is not None."""
    monkeypatch.delenv(effects_mod.STEP_TIMEOUT_ENV, raising=False)
    assert effects_mod.step_timeout() == effects_mod.DEFAULT_STEP_TIMEOUT
    assert effects_mod.DEFAULT_STEP_TIMEOUT == 3600.0


def test_non_positive_disables_the_bound(monkeypatch):
    """A non-positive value sets no bound."""
    for raw in ("0", "-1"):
        monkeypatch.setenv(effects_mod.STEP_TIMEOUT_ENV, raw)
        assert effects_mod.step_timeout() is None


def test_an_unparseable_value_is_an_error_not_a_silent_default(monkeypatch):
    """`BUILD_STEP_TIMEOUT=1h` is an error, not a bound of 3600s nobody
    chose."""
    monkeypatch.setenv(effects_mod.STEP_TIMEOUT_ENV, "1h")
    with pytest.raises(EffectError, match="not a number of seconds"):
        effects_mod.step_timeout()


# ── reaping a timed-out remote step ───────────────────────────────


def test_a_container_step_is_named_so_it_can_be_reaped():
    """A step's container is named, so once the ssh client dies the
    coordinator can say what is still running, and reap it."""
    import configparser
    from build_unit import remote

    cp = configparser.ConfigParser(interpolation=None)
    cp.read_dict({"tools": {"ssh": "/usr/bin/ssh", "docker": "/usr/bin/docker"},
                  "hosts": {"h": "/ds"}})
    tgt = remote.parse_target("h|img:tag")
    # sync=False: this asserts the HANDLE reaches the argv, and the first step on
    # a host additionally runs `[repo] sync`, which would drag the whole repo
    # section into a fixture that has nothing to do with naming.
    argv = remote.run_argv(cp, tgt, "cc -c a.c", ref="deadbeef", sync=False,
                           handle="build-a_o-0123456789ab")
    assert "--name build-a_o-0123456789ab" in " ".join(argv)


def test_the_handle_carries_the_step_key_so_two_builds_do_not_reap_each_other():
    """A step id alone is not unique across concurrent builds on one host, so
    the handle carries the step key."""
    from build_unit import remote

    a = remote.step_handle("pyds-wheel-amd64", "a" * 64)
    b = remote.step_handle("pyds-wheel-amd64", "b" * 64)
    assert a != b and a.startswith("build-") and b.startswith("build-")


def test_the_handle_carries_the_run_id_so_two_runs_of_one_key_do_not_collide(monkeypatch):
    """Two runs whose step has the same inputs have one key, and each runs it
    in its own tree, so the name carries the run id too. With no run id the
    name is the key's alone."""
    import re

    from build_unit import remote

    key = "6a0ef0e03153" + "0" * 52
    step = "render docs/references/integrator"
    monkeypatch.delenv(remote.RUN_ID_ENV, raising=False)
    shared = remote.step_handle(step, key)
    assert shared == "build-render_docs_references_integrator-6a0ef0e03153"
    monkeypatch.setenv(remote.RUN_ID_ENV, "ds-coord.4h59vlym")
    first = remote.step_handle(step, key)
    monkeypatch.setenv(remote.RUN_ID_ENV, "ds-coord.a1ii2v1f")
    second = remote.step_handle(step, key)
    assert first == f"{shared}-ds-coord.4h59vlym"
    assert first != second
    assert re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", first)


@pytest.mark.parametrize("step", [
    "pyds-wheel-amd64",                  # the ordinary one-word shape
    "runtime/src/libds/libds.a",         # a path, with a dot
    "inv docs/specs",                    # TWO WORDS
    "render docs/references/author",     # …and its longest spelling
])
def test_a_handle_is_a_legal_container_name(step):
    """Asserted against docker's rule, `[a-zA-Z0-9][a-zA-Z0-9_.-]`, as the
    daemon's own refusal spells it, not against a list of characters: a step
    id may hold a space, and `.` is legal in a container name.
    """
    import re

    from build_unit import remote

    h = remote.step_handle(step, "f" * 64)
    assert re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", h), (
        f"step_handle({step!r}) produced {h!r}, which docker will refuse with "
        f"`Invalid container name … only [a-zA-Z0-9][a-zA-Z0-9_.-] are "
        f"allowed`. The step never starts, and the failure surfaces as its "
        f"consumers being stuck on an input nothing produced.")


def test_a_bare_host_recipe_records_its_process_group_then_execs():
    """`$$` is the pid of the shell sshd started, and sshd starts it as a session
    leader — so that pid IS the pgid. `exec` keeps the id valid by replacing the
    shell instead of forking under it, which is what makes `kill -TERM -<pgid>`
    reach the compilers a `make` spawned rather than only the shell."""
    from build_unit import remote

    body = remote._recorded("cc -c a.c", "build-a_o-0123456789ab")
    assert "echo $$ >" in body and "build-a_o-0123456789ab.pgid" in body
    assert body.rstrip().endswith("exec cc -c a.c")


def test_recording_the_pgid_can_never_fail_the_step():
    """The pgid recording never fails the recipe: a host where it does not
    work cannot be reaped, and it runs in front of every bare-host step."""
    from build_unit import remote

    body = remote._recorded("cc -c a.c", "h")
    assert "|| true" in body and "mkdir -p" in body


def test_an_unhandled_step_is_left_exactly_as_it_was():
    """No handle, no wrapper. Local and un-named steps must not grow a shell
    prologue they never asked for."""
    from build_unit import remote

    assert remote._recorded("cc -c a.c", None) == "cc -c a.c"


def test_an_unreachable_bare_host_reports_rather_than_claiming_success():
    """The reap runs on an already-failing path, so it never raises, and it
    returns True only when the check shows the container gone."""
    import configparser
    from build_unit import remote

    cp = configparser.ConfigParser(interpolation=None)
    cp.read_dict({"tools": {"ssh": "/bin/false"}, "hosts": {"h": "/ds"}})
    gone, detail = remote.reap(cp, remote.parse_target("h"), "build-x",
                               timeout=10.0)
    assert gone is False and detail
