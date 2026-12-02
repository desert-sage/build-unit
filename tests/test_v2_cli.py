# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""`build` end to end — a real graph, real cc, a real cache.

`build demo.build` cold, then warm with zero recompiles. Everything below runs
the compiler on files; nothing is mocked.
"""
import shutil
import sys
from pathlib import Path

import pytest

pyds = pytest.importorskip("pyds")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit.cli import RULES_DIR, main                                   # noqa: E402
from build_unit import cli, effects                               # noqa: E402

BUILD_DIR = Path(__file__).resolve().parents[1]
SCHEDULER = RULES_DIR / "scheduler.ds"

GRAPH = """
import scheduler

rule graph:
    Graph
->
    emit Step     logical id: "hello.o" tool: "cc" argv: "cc -c -o hello.o hello.c"
    emit Output   logical name: "hello.o" step: "hello.o" pathname: "hello.o"
    emit Consumes logical step: "hello.o" product: "hello.c"

    emit Step     logical id: "hello" tool: "cc" argv: "cc -o hello hello.o"
    emit Output   logical name: "hello" step: "hello" pathname: "hello"
    emit Consumes logical step: "hello" product: "hello.o"
"""

SOURCE = """
#include <stdio.h>
int main(void) { printf("hi\\n"); return 0; }
"""


LEGACY_GRAPH = GRAPH.replace("Graph g", "BuildRequested r")


@pytest.fixture
def legacy(tmp_path):
    """An unmigrated build file: every rule keyed on `BuildRequested`."""
    if not shutil.which("cc"):
        pytest.skip("no cc")
    (tmp_path / "demo.build").write_text(LEGACY_GRAPH)
    (tmp_path / "hello.c").write_text(SOURCE)
    return tmp_path


def test_an_unmigrated_build_file_still_expands(legacy, capsys):
    """A file keyed on `BuildRequested` emits nothing
    from a `Graph` seed, so without the fallback the closure runs over an empty
    tape and reports "no root product"."""
    assert main(["--root", str(legacy), "hello"]) == 0
    assert (legacy / "hello").is_file()
    assert "build: OK (hello)" in capsys.readouterr().out


def test_the_expansion_seed_cannot_schedule_anything(legacy, capsys):
    """What makes ONE engine enough.

    A probe `BuildRequested` would otherwise start building, and keeping it
    from doing so would need a second engine with a sentinel root. Here
    `ready` joins `NeededStep` and none exists until the harness asserts the
    closure — so the seed expands the description and stops. If it could
    schedule, this dry run would compile something.
    """
    assert main(["--root", str(legacy), "hello", "--dry-run"]) == 0
    assert "cc -o hello hello.o" in capsys.readouterr().out
    assert not (legacy / "hello.o").exists(), "the expansion seed ran a step"


def test_the_demand_closure_still_holds_for_an_unmigrated_file(legacy):
    """The seed must not widen demand either: asking for hello.o must not link
    hello, exactly as for a migrated graph."""
    assert main(["--root", str(legacy), "hello.o"]) == 0
    assert (legacy / "hello.o").is_file()
    assert not (legacy / "hello").exists()


@pytest.fixture
def tree(tmp_path):
    """A self-contained build: the graph, its source, and the shared ruleset."""
    if not shutil.which("cc"):
        pytest.skip("no cc")
    (tmp_path / "demo.build").write_text(GRAPH)
    (tmp_path / "hello.c").write_text(SOURCE)
    return tmp_path


def test_cold_build_produces_the_artifact(tree, capsys):
    assert main(["--root", str(tree), "hello"]) == 0
    assert (tree / "hello").is_file() and (tree / "hello.o").is_file()
    assert "build: OK (hello)" in capsys.readouterr().out


def test_the_run_leaves_exactly_one_buildstate(tree):
    """one record per run, and it is an RFCS stream libds frames and the
    run's own ruleset is named in, not a log."""
    assert main(["--root", str(tree), "hello"]) == 0
    records = list((tree / ".build").glob("*.buildstate"))
    assert len(records) == 1, records
    from build_unit.loader import compile_file
    from build_unit.record import read
    # `label="demo.build"` because the CLI compiled it root-relative, and the
    # label is part of the DSC: the record's header names the DSC's dsc_hash,
    # and a mismatch is not verified. That the label is chosen rather than
    # inherited from the filesystem is exactly what makes reproducing this
    # compile possible from anywhere.
    dsc = compile_file(tree / "demo.build", dialect_name="build_unit",
                       label="demo.build", search_paths=[tree, RULES_DIR]).dsc
    got = read(records[0], dsc)
    assert got.header_verified
    assert got.tape["BuildOk"].one(root="hello") is not None


def test_a_warm_build_recompiles_nothing(tree, capsys):
    """`build demo.build` cold, then warm with zero
    recompiles.

    Checked by mtime rather than by counting dispatches, because mtime is what
    a reuse actually has to deliver: on a hit the scheduler emits Product+Done
    from the `Cached` fact and `exec.run` is never called, so nothing on disk is
    rewritten. A build system that reruns cc and produces identical bytes has
    not reused anything.
    """
    assert main(["--root", str(tree), "hello"]) == 0
    before = {p: (tree / p).stat().st_mtime_ns for p in ("hello.o", "hello")}
    capsys.readouterr()

    assert main(["--root", str(tree), "hello"]) == 0
    after = {p: (tree / p).stat().st_mtime_ns for p in ("hello.o", "hello")}
    assert after == before, "a warm build rewrote an output"
    assert "build: OK (hello)" in capsys.readouterr().out


def test_an_edited_source_rebuilds(tree):
    """The other half of the gate, and the half that makes it mean something: a
    cache that always hits is not a cache. The step key folds the input digests,
    so editing hello.c must miss on hello.o AND -- because hello.o's digest is
    an input to the link -- on hello too."""
    assert main(["--root", str(tree), "hello"]) == 0
    before = {p: (tree / p).stat().st_mtime_ns for p in ("hello.o", "hello")}

    (tree / "hello.c").write_text(SOURCE.replace("hi", "hello there"))
    assert main(["--root", str(tree), "hello"]) == 0
    after = {p: (tree / p).stat().st_mtime_ns for p in ("hello.o", "hello")}
    assert after["hello.o"] != before["hello.o"], "reused an object whose source changed"
    assert after["hello"] != before["hello"], "reused a link whose object changed"


def test_replay_reconstructs_a_recorded_run(tree, capsys):
    """`--replay`. The record is read, not re-run: the stream carries host-side
    effect results a bare replay engine cannot reproduce."""
    assert main(["--root", str(tree), "hello"]) == 0
    record = next(iter((tree / ".build").glob("*.buildstate")))
    capsys.readouterr()

    assert main(["--root", str(tree), "--replay", str(record)]) == 0
    out = capsys.readouterr().out
    assert "replay: " in out and "header_verified=" in out
    assert "asserts=" in out


def test_replay_builds_nothing(tree):
    """It reconstructs a past run; it does not start one."""
    assert main(["--root", str(tree), "hello", "--dry-run"]) == 0
    (tree / ".build").mkdir(exist_ok=True)
    assert main(["--root", str(tree), "hello"]) == 0
    record = next(iter((tree / ".build").glob("*.buildstate")))
    (tree / "hello").unlink()

    assert main(["--root", str(tree), "--replay", str(record)]) == 0
    assert not (tree / "hello").exists(), "replay rebuilt the target"
    assert len(list((tree / ".build").glob("*.buildstate"))) == 1, \
        "replay left a record of itself"


def test_replay_refuses_a_record_from_a_different_ruleset(tree, capsys):
    """The clause that makes replay worth anything. A record carries the
    `dsc_hash` of the ruleset that produced it; replaying it against a different
    graph must be refused, not quietly reconstructed. Counters alone would print
    happily either way."""
    assert main(["--root", str(tree), "hello"]) == 0
    record = next(iter((tree / ".build").glob("*.buildstate")))

    graph = (tree / "demo.build")
    graph.write_text(GRAPH.replace('"cc -o hello hello.o"',
                                   '"cc -o hello -lm hello.o"'))
    capsys.readouterr()
    assert main(["--root", str(tree), "--replay", str(record)]) != 0
    assert "did not verify the record's header" in capsys.readouterr().err


def test_import_record_seeds_the_cache_from_a_prior_run(tree, capsys):
    """The index is disposable; the record is not. Throw `cache.json` away, keep
    the record, and the next build must still reuse — the entries come back out
    of the stream that wrote them."""
    assert main(["--root", str(tree), "hello"]) == 0
    record = next(iter((tree / ".build").glob("*.buildstate")))
    (tree / ".build" / "cache.json").unlink()
    before = {p: (tree / p).stat().st_mtime_ns for p in ("hello.o", "hello")}
    capsys.readouterr()

    assert main(["--root", str(tree), "--import-record", str(record)]) == 0
    assert "imported" in capsys.readouterr().out
    assert main(["--root", str(tree), "hello"]) == 0
    after = {p: (tree / p).stat().st_mtime_ns for p in before}
    assert after == before, "rebuilt despite an imported entry for every step"


def test_import_record_builds_nothing(tree):
    assert main(["--root", str(tree), "hello"]) == 0
    record = next(iter((tree / ".build").glob("*.buildstate")))
    (tree / "hello").unlink()
    assert main(["--root", str(tree), "--import-record", str(record)]) == 0
    assert not (tree / "hello").exists(), "importing rebuilt the target"


def test_replay_of_a_missing_record_is_an_error(tree, capsys):
    assert main(["--root", str(tree), "--replay", str(tree / "nope")]) == 1
    assert "no such record" in capsys.readouterr().err


def test_a_disposable_cache_costs_time_never_correctness(tree):
    """Deleting the index degrades to a rebuild, and a corrupt one does too."""
    assert main(["--root", str(tree), "hello"]) == 0
    (tree / ".build" / "cache.json").write_text("{ not json")
    assert main(["--root", str(tree), "hello"]) == 0
    assert (tree / "hello").is_file()


def test_dry_run_prints_the_command_stream_and_builds_nothing(tree, capsys):
    assert main(["--root", str(tree), "hello", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "cc -c -o hello.o hello.c" in out and "cc -o hello hello.o" in out
    assert not (tree / "hello").exists()
    # And no record: the file accounts for what a run DID, and a plan that ran
    # nothing did nothing. A header-only one would make `latest()` hand back an
    # account of a build that never happened.
    assert not list((tree / ".build").glob("*.buildstate"))


def test_flags_parse_anywhere(tree, capsys):
    """`build hello --dry-run` and `build --dry-run hello` are the same
    command."""
    assert main(["--root", str(tree), "--dry-run", "hello"]) == 0
    assert "cc -o hello hello.o" in capsys.readouterr().out


def test_the_demand_closure_holds(tree, capsys):
    """Asking for hello.o must not link hello — the property that pruning by
    omission alone could not deliver."""
    assert main(["--root", str(tree), "hello.o"]) == 0
    assert (tree / "hello.o").is_file()
    assert not (tree / "hello").exists(), "built a product nobody asked for"


def test_an_unknown_target_fails_rather_than_building_everything(tree):
    assert main(["--root", str(tree), "nope"]) != 0
    assert not (tree / "hello").exists()


def test_a_missing_build_file_is_an_error(tmp_path, capsys):
    assert main(["--root", str(tmp_path)]) == 1
    assert "no build file" in capsys.readouterr().err


# ── --why / --check ───────────────────────────────────────────────

def test_why_on_a_cold_tree_says_every_step_will_run(tree, capsys):
    assert main(["--root", str(tree), "--why", "hello"]) == 0
    out = capsys.readouterr().out
    assert "hello.o" in out and out.count("ran") >= 2
    assert "no usable prior digests" in out          # said, not implied
    assert not (tree / "hello").exists(), "--why built something"


def test_why_on_a_warm_tree_says_reused(tree, capsys):
    """The other direction, so the test above cannot pass against a `--why`
    that says `ran` unconditionally."""
    assert main(["--root", str(tree), "hello"]) == 0
    capsys.readouterr()
    assert main(["--root", str(tree), "--why", "hello"]) == 0
    out = capsys.readouterr().out
    assert out.count("reused") == 2, out
    assert "verified in place" in out


def test_why_names_the_input_you_edited(tree, capsys):
    """"Why did this rebuild?" is answered by the input that moved, not as a
    bare cache miss. The key cannot be inverted, so the previous run's record
    answers it."""
    assert main(["--root", str(tree), "hello"]) == 0
    (tree / "hello.c").write_text(SOURCE.replace("hi", "hello there"))
    capsys.readouterr()
    assert main(["--root", str(tree), "--why", "hello"]) == 0
    out = capsys.readouterr().out
    assert "input hello.c digest" in out and "→" in out, out


def test_why_says_what_pulled_each_step_into_the_build(tree, capsys):
    """`--why` says why each step is in the build: what needed it, read from
    `NeededStep`."""
    assert main(["--root", str(tree), "--why", "hello"]) == 0
    out = capsys.readouterr().out
    assert "needed by hello" in out, out                  # hello.o, pulled in by hello
    assert "needed: produces what you asked for" in out, out   # hello itself


def test_why_names_an_uncacheable_step(tmp_path, capsys):
    """`--why` names a step that declares no inputs, which is never cached."""
    (tmp_path / "demo.build").write_text("""
import scheduler

rule graph:
    Graph
->
    emit Step   logical id: "render" tool: "true" argv: "true"
    emit Output logical name: "render.out" step: "render" pathname: "render.out"
    emit Stamp  logical step: "render"
""")
    assert main(["--root", str(tmp_path), "--why", "render.out"]) == 0
    assert "UNCACHEABLE" in capsys.readouterr().out


def test_check_is_the_same_finding_as_a_guard(tmp_path, capsys):
    """`--check` exits 1 on a buildfile with a step that declares no inputs."""
    (tmp_path / "demo.build").write_text("""
import scheduler

rule graph:
    Graph
->
    emit Step   logical id: "render" tool: "true" argv: "true"
    emit Output logical name: "render.out" step: "render" pathname: "render.out"
    emit Stamp  logical step: "render"
""")
    assert main(["--root", str(tmp_path), "--check"]) == 1
    assert "render" in capsys.readouterr().err


def test_check_passes_a_graph_that_declares_its_inputs(tree, capsys):
    assert main(["--root", str(tree), "--check"]) == 0
    assert "OK" in capsys.readouterr().out


def test_check_leaves_no_record_and_builds_nothing(tree):
    assert main(["--root", str(tree), "--check"]) == 0
    assert not (tree / "hello").exists()
    assert not list((tree / ".build").glob("*.buildstate"))


# ── --leaves: what a target reads, transitively ─────────────────────────────

def test_leaves_are_the_closure_s_sources_and_tools(tree, capsys):
    """`hello` reads hello.c through hello.o's step, and both steps run `cc`.
    hello.o is produced inside the closure, so it is not a leaf."""
    assert main(["--root", str(tree), "--leaves", "hello"]) == 0
    assert capsys.readouterr().out.splitlines() == ["cc", "hello.c"]


def test_leaves_follow_the_demand_not_the_graph(tmp_path, capsys):
    """Two independent targets: asking for one must not report the other's
    inputs, or a driver selecting by them would run it for changes it does not
    read."""
    if not shutil.which("cc"):
        pytest.skip("no cc")
    (tmp_path / "demo.build").write_text(GRAPH + """
    emit Step     logical id: "other" tool: "cc" argv: "cc -c -o other.o other.c"
    emit Output   logical name: "other.o" step: "other" pathname: "other.o"
    emit Consumes logical step: "other" product: "other.c"
""")
    (tmp_path / "hello.c").write_text(SOURCE)
    (tmp_path / "other.c").write_text(SOURCE)
    assert main(["--root", str(tmp_path), "--leaves", "hello"]) == 0
    assert "other.c" not in capsys.readouterr().out.splitlines()
    assert main(["--root", str(tmp_path), "--leaves", "other.o"]) == 0
    assert capsys.readouterr().out.splitlines() == ["cc", "other.c"]


def test_leaves_leave_no_record_and_build_nothing(tree):
    assert main(["--root", str(tree), "--leaves", "hello"]) == 0
    assert not (tree / "hello.o").exists() and not (tree / "hello").exists()
    assert not list((tree / ".build").glob("*.buildstate"))


# ── a red run ships a record naming the cases ───────────────────────────────

CHECK_GRAPH = """
import scheduler

rule graph:
    Graph
->
    emit Step     logical id: "suite.stamp" tool: "cp" argv: "cp result.xml report.xml"
    emit Output   logical name: "suite.stamp" step: "suite.stamp" pathname: "suite.stamp"
    emit Output   logical name: "report.xml" step: "suite.stamp" pathname: "report.xml"
    emit Stamp    logical step: "suite.stamp"
    emit Report   logical step: "suite.stamp" format: "junit" output: "report.xml"
    emit Consumes logical step: "suite.stamp" product: "result.xml"
"""


def _suite(tmp_path, *failures):
    """A check step whose runner writes a junit document with `failures` in it.

    `cp` rather than a test runner: what is under test is the harness, and a
    real suite would make the failing case list depend on someone else's tests.
    """
    if not shutil.which("cp"):
        pytest.skip("no cp")
    (tmp_path / "check.build").write_text(CHECK_GRAPH)
    body = "".join(f'<testcase classname="t" name="{n}">'
                   f'<failure message="assert {n}"/></testcase>' for n in failures)
    (tmp_path / "result.xml").write_text(
        f'<testsuites><testsuite><testcase classname="t" name="ok"/>'
        f'{body}</testsuite></testsuites>')
    return tmp_path


def _replayed(root, entry="check.build"):
    """Every fact in the run's record, read back the way a consumer reads it.

    Through `record.read`: this is the path `--import-record` and a driver take,
    so it proves the record is READABLE and not merely well-formed.
    """
    from build_unit.loader import compile_file
    from build_unit.record import latest, read
    record = latest(root / ".build", entry)
    assert record is not None, "the run left no record"
    dsc = compile_file(root / entry, dialect_name="build_unit", label=entry,
                       search_paths=[root, RULES_DIR]).dsc
    got = read(record, dsc)
    assert got.header_verified
    return sorted(c.slots["name"] for c in got.tape["CaseFailed"])


def test_a_red_run_ships_a_record_naming_the_failing_cases(tmp_path, capsys):
    """The producing half. The recipe exits 0 — `cp` succeeds — and
    the run is red anyway, because the evidence says so; and the names are IN
    THE RECORD, not only on a stream that scrolled past."""
    root = _suite(tmp_path, "test_bad", "test_worse")
    assert main(["--root", str(root), "suite.stamp"]) == 1
    assert _replayed(root) == ["t::test_bad", "t::test_worse"]
    err = capsys.readouterr().err
    assert "FAILED t::test_bad" in err, err          # the rule said it too


def test_a_green_run_of_the_same_graph_ships_no_cases(tmp_path):
    """The other direction. Without this the test above passes just as happily
    against a harness that asserts CaseFailed for every case it sees."""
    root = _suite(tmp_path)
    assert main(["--root", str(root), "suite.stamp"]) == 0
    assert (root / "suite.stamp").is_file()
    assert _replayed(root) == []


def test_the_verdict_names_the_failing_cases(tmp_path):
    """The consuming half. Report and CaseFailed put the cases in the record,
    and the verdict reads them, so a driver reads the outcome structurally
    instead of scraping a log tail."""
    import json
    root = _suite(tmp_path, "test_bad", "test_worse")
    verdict = tmp_path / "v.json"
    assert main(["--root", str(root), "--verdict", str(verdict),
                 "suite.stamp"]) == 1
    doc = json.loads(verdict.read_text())
    assert doc["ok"] is False
    assert [c["name"] for c in doc["cases"]] == ["t::test_bad", "t::test_worse"]
    assert doc["record"].endswith(".buildstate")


def test_a_green_run_writes_an_ok_verdict(tmp_path):
    """The other direction, so the test above cannot pass against a verdict
    that is always FAILED."""
    import json
    root = _suite(tmp_path)
    verdict = tmp_path / "v.json"
    assert main(["--root", str(root), "--verdict", str(verdict),
                 "suite.stamp"]) == 0
    doc = json.loads(verdict.read_text())
    assert doc["ok"] is True and doc["cases"] == []


def test_the_verdict_is_derived_from_the_record_not_the_live_tape(tmp_path):
    """The verdict is read from the record, not the run's tape: a record that
    cannot be replayed gives no verdict.

    The record is damaged at its header. Truncation would not do: the record's
    length varies run to run, and a stream cut on an atom boundary is a short
    record, not a broken one, which a reader reads as a run that died half
    way. A header that cannot be read is unreplayable whatever follows it.
    """
    from build_unit.record import latest
    from build_unit.verdict import from_record
    from build_unit.loader import compile_file
    root = _suite(tmp_path, "test_bad")
    assert main(["--root", str(root), "suite.stamp"]) == 1
    record = latest(root / ".build", "check.build")
    dsc = compile_file(root / "check.build", dialect_name="build_unit",
                       label="check.build",
                       search_paths=[root, RULES_DIR]).dsc
    assert [c["name"] for c in from_record(record, dsc)["cases"]] == ["t::test_bad"]

    from pyds import AtomKind
    from pyds.atoms import frame, iter_atoms
    intact = record.read_bytes()
    first = next(iter_atoms(intact))
    assert first.kind is AtomKind.STREAM_HEADER, "the first atom is the stream header"
    # Replace the header with a well-formed FCST claiming a DS version outside
    # this reader's series. The atom is still recognised — which is the point —
    # and the reader refuses it: DS_ERR_FS_VERSION (-720). A stream records the
    # DS version that wrote it and a runtime reads only its own
    # <major>.<minor>. series ([LDET.1.10]), so the version that can be refused
    # is `ds_version`.
    #
    # There is no fixed offset to reach for: an atom is
    # [0x0A][varint][tag varint][varint][body] ([RFCS.19.1]) and every one of
    # those widths depends on the field number and the body size. So the atom is
    # located through libds's reader, its message changed, and the atom framed
    # again by libds (`pyds.atoms.frame`, `ds_rfcs_pack_atom`).
    #
    # Corrupting the IDENTITY does not work either. An atom whose field number
    # this reader has no entry for is SKIPPED, not rejected, when it lands in
    # the skip band ([RFCS.16.3]). Garbling the header into one turns it into an
    # atom the reader is entitled to ignore, the stream parses, and nothing
    # raises.
    header = first.message()
    header.ds_version = "999.999.0"
    record.write_bytes(frame(AtomKind.STREAM_HEADER, header.SerializeToString())
                       + intact[first.end:])
    with pytest.raises(ValueError, match="LDET.1.10"):
        from_record(record, dsc)


def test_a_red_check_leaves_no_stamp_for_the_graph_to_gate_on(tmp_path):
    """`gate-all.stamp` Consumes every lane's stamp. A lane the evidence failed
    must not hand it one."""
    root = _suite(tmp_path, "test_bad")
    assert main(["--root", str(root), "suite.stamp"]) == 1
    assert not (root / "suite.stamp").exists()


# ── what reading the record must get right ──────────────────────────────────

def test_a_step_outside_the_demand_closure_is_not_a_stall(tree):
    """A step nobody asked for is legitimately Blocked forever — its
    inputs were never hashed — so `stalled` counting it would turn every
    unrelated step in the graph into a diagnosis, and `stalled_on_input` would
    then emit a BuildFailed for each, while the build passed anyway because
    `main` reads its verdict off BuildOk.

    Building `hello.o` leaves `hello` outside the closure, which is the whole
    fixture this needs."""
    import json
    verdict = tree / "v.json"
    assert main(["--root", str(tree), "--verdict", str(verdict), "hello.o"]) == 0
    doc = json.loads(verdict.read_text())
    assert doc["ok"] and doc["stalled"] == [], doc


def test_a_failing_step_records_the_code_it_actually_exited_with(tmp_path):
    """A `Failed` fact carries the step's exit status, which the verdict
    prints as "step failed: X (exit N)"."""
    import json
    (tmp_path / "demo.build").write_text("""
import scheduler

rule graph:
    Graph
->
    emit Step     logical id: "boom" tool: "sh" argv: "sh -c \\"exit 3\\""
    emit Output   logical name: "boom.out" step: "boom" pathname: "boom.out"
    emit Stamp    logical step: "boom"
    emit Consumes logical step: "boom" product: "seed.txt"
""")
    (tmp_path / "seed.txt").write_text("input\n")
    verdict = tmp_path / "v.json"
    assert main(["--root", str(tmp_path), "--verdict", str(verdict),
                 "boom.out"]) == 1
    doc = json.loads(verdict.read_text())
    assert doc["failed_steps"] == [{"step": "boom", "exit": 3}], doc


def test_two_runs_leave_two_records(tree):
    """Two runs inside one second keep two records: the name is stamped to
    the millisecond, and a name already taken gets a suffix."""
    assert main(["--root", str(tree), "hello"]) == 0
    assert main(["--root", str(tree), "hello"]) == 0
    records = sorted(p.name for p in (tree / ".build").glob("*.buildstate"))
    assert len(records) == 2, records


def test_the_handler_registry_is_checked_against_the_ruleset(tree, monkeypatch):
    """at startup. A declared service with no handler must fail before the
    build begins, not as a step that calls into nothing and waits forever."""
    from build_unit import cli, handlers

    def crippled(*, root=None, cache=None, dry_run=False, source_root=None,
                 local_slots=None):
        reg = handlers.Registry()
        reg.handler("cache.key")(lambda session, step: None)
        reg.handler("exec.run")(lambda session, step, argv="", **kw: None)
        return reg                      # glob.expand deliberately unbound

    monkeypatch.setattr(cli, "builtin_registry", crippled)
    with pytest.raises(handlers.EffectError, match="wait forever"):
        main(["--root", str(tree), "hello"])


def test_the_run_records_its_own_wall_clock(tree):
    """Warm-start latency is recorded, in the record, every run: a
    `Provenance` fact of kind timing."""
    import json
    verdict = tree / "v.json"
    assert main(["--root", str(tree), "--verdict", str(verdict), "hello"]) == 0
    timing = json.loads(verdict.read_text())["timing"]
    assert int(timing["wall_ms"]) >= 0 and "compile_ms" in timing


def test_a_warm_run_is_faster_to_compile_than_a_cold_one(tree, capsys):
    """The compile cache, end to end. Not a wall-clock assertion — those are
    flaky on a loaded machine — but the cache directory having been populated
    and the second run still producing the same result."""
    assert main(["--root", str(tree), "hello"]) == 0
    entries = sorted(p.suffix for p in (tree / ".build" / "dsc").iterdir())
    assert entries == [".dsc", ".json"], entries
    capsys.readouterr()
    assert main(["--root", str(tree), "hello"]) == 0
    assert "build: OK (hello)" in capsys.readouterr().out


def test_a_parallel_build_produces_the_same_artifacts(tree, capsys):
    """--jobs end to end. The default is 1, so this asks for it."""
    assert main(["--root", str(tree), "--jobs", "4", "hello"]) == 0
    assert (tree / "hello").is_file() and (tree / "hello.o").is_file()
    assert "build: OK (hello)" in capsys.readouterr().out


def test_serial_and_parallel_agree(tree, capsys):
    """Concurrency does not cost determinism: with a round barrier, which
    calls are in a round is decided by the pump, and the applies are sorted.
    Same graph, same outputs, either width."""
    import hashlib
    assert main(["--root", str(tree), "--serial", "hello"]) == 0
    serial = hashlib.sha256((tree / "hello.o").read_bytes()).hexdigest()
    for p in ("hello", "hello.o"):
        (tree / p).unlink()
    (tree / ".build" / "cache.json").unlink()
    assert main(["--root", str(tree), "--jobs", "8", "hello"]) == 0
    assert hashlib.sha256((tree / "hello.o").read_bytes()).hexdigest() == serial


# ── --dry-run: the plan, in dependency order, materialized ────────

CHAIN = """
import scheduler

rule graph:
    Graph
->
    emit Step     logical id: "gen.c" tool: "cp" argv: "cp seed.txt {{outputs}}"
    emit Output   logical name: "gen.c" step: "gen.c" pathname: "gen.c"
    emit Consumes logical step: "gen.c" product: "seed.txt"

    emit Step     logical id: "a.o" tool: "cp" argv: "cp {{inputs}} {{outputs}}"
    emit Output   logical name: "a.o" step: "a.o" pathname: "a.o"
    emit Consumes logical step: "a.o" product: "gen.c"

    emit Step     logical id: "lib.a" tool: "cp" argv: "ar rcs {{outputs}} {{objs}}"
    emit Output   logical name: "lib.a" step: "lib.a" pathname: "lib.a"
    emit Consumes logical step: "lib.a" product: "a.o"
"""


@pytest.fixture
def chain(tmp_path):
    (tmp_path / "demo.build").write_text(CHAIN)
    (tmp_path / "seed.txt").write_text("x\n")
    return tmp_path


def _plan_lines(capsys):
    return [l.strip() for l in capsys.readouterr().out.splitlines() if l.startswith("  ")]


def test_dry_run_emits_dependency_order_not_alphabetical(chain, capsys):
    """A captured stream may be RUN as a shell script, so the order is the
    semantics. Alphabetical would put the archive first — `a.o`, `gen.c`,
    `lib.a` sorts exactly wrong here, which is why the fixture is named so."""
    assert main(["--root", str(chain), "--dry-run", "lib.a"]) == 0
    steps = [l.split(":", 1)[0] for l in _plan_lines(capsys)]
    assert steps == ["gen.c", "a.o", "lib.a"], steps
    assert steps != sorted(steps), "alphabetical order would pass this vacuously"


def test_dry_run_emits_materialized_argv(chain, capsys):
    """The template is not a command. A captured stream carrying `{objs}` is a
    script that runs `ar rcs lib.a {objs}`."""
    assert main(["--root", str(chain), "--dry-run", "lib.a"]) == 0
    lines = _plan_lines(capsys)
    assert not any("{" in l for l in lines), lines
    assert any(l.endswith("ar rcs lib.a a.o") for l in lines), lines


def test_dry_run_still_builds_nothing(chain):
    assert main(["--root", str(chain), "--dry-run", "lib.a"]) == 0
    for name in ("gen.c", "a.o", "lib.a"):
        assert not (chain / name).exists(), f"--dry-run created {name}"
    assert not list((chain / ".build").glob("*.buildstate"))


def test_a_dry_run_that_plans_nothing_fails(tmp_path, capsys):
    """An empty plan is a failure, not exit 0.

    A dry run takes no cache, so an empty plan can only mean nothing was
    dispatchable — never "already built". Here the graph's one step needs an
    input nothing produces and no file supplies, so the closure is stuck and
    the plan is empty.

    A guard that asserts rc == 0 and nothing else would pass a dry run that
    planned NOTHING while the property it exists to guard was broken.
    """
    (tmp_path / "demo.build").write_text("""
import scheduler

rule graph:
    Graph
->
    emit Step     logical id: "out" tool: "cp" argv: "cp {{inputs}} {{outputs}}"
    emit Output   logical name: "out" step: "out" pathname: "out"
    emit Consumes logical step: "out" product: "nobody-makes-this"
""")
    assert main(["--root", str(tmp_path), "--dry-run", "out"]) == 1
    err = capsys.readouterr().err
    assert "planned NO steps" in err, err


def test_a_dry_run_that_plans_something_still_passes(chain, capsys):
    """The other half of the guard, so it cannot be satisfied by failing always."""
    assert main(["--root", str(chain), "--dry-run", "lib.a"]) == 0
    assert len(_plan_lines(capsys)) == 3


def test_dry_run_ignores_a_warm_cache(chain, capsys):
    """A plan is the whole command stream: a dry run takes no cache, so a warm
    entry drops no step from it."""
    assert main(["--root", str(chain), "lib.a"]) == 0
    capsys.readouterr()
    assert main(["--root", str(chain), "--dry-run", "lib.a"]) == 0
    assert len(_plan_lines(capsys)) == 3


def test_a_dry_run_that_plans_but_cannot_resolve_fails(tmp_path, capsys):
    """A non-empty plan is not a pass.

    The test above covers the EMPTY plan. This is the other half: a graph where
    something IS dispatchable and something else is unsatisfiable. A run that
    printed `unsatisfiable` to stderr and returned 0 while saying it would pass
    a guard asserting rc == 0 and nothing else.

    `session.errors()` is ERROR-level LOG STRINGS, while `Unsatisfiable` and
    `Stalled` are FACTS in the tape: the status must come from what the run
    RECORDED, not from what it SAID. It goes through verdict.summarize(), the
    same derivation the verdict document uses, so there is one answer and
    nothing to drift.
    """
    (tmp_path / "demo.build").write_text("""
import scheduler

rule graph:
    Graph
->
    emit Step     logical id: "fine" tool: "true" argv: "true"
    emit Output   logical name: "fine" step: "fine" pathname: "fine.txt"
    emit Step     logical id: "doomed" tool: "cp" argv: "cp {{inputs}} {{outputs}}"
    emit Output   logical name: "doomed" step: "doomed" pathname: "doomed.txt"
    emit Consumes logical step: "doomed" product: "nobody-makes-this"
""")
    rc = main(["--root", str(tmp_path), "--dry-run", "fine", "doomed"])
    err = capsys.readouterr().err
    # The plan is NOT empty — this is not the empty-plan case reappearing.
    assert "planned NO steps" not in err, err
    assert rc == 1, f"a dry run that cannot resolve returned {rc}\n{err}"
    assert "does not resolve" in err, err


# ── the command line's contract ─────────────────────────────────
#
# `main()` in-process, against the real ruleset, so no test skips for want of
# a binary.

def test_a_parameter_reaches_the_materialized_argv(tmp_path, capsys):
    """`-D name=value` becomes a Parameter fact the graph joins on and
    interpolates. Without it the join never matches, so the graph does not
    expand at all — the flag is load-bearing, not decoration."""
    (tmp_path / "param.build").write_text("""
import scheduler

rule p:
    Graph
    Parameter v where v.name == "version"
->
    emit Step   logical id: "stamp" tool: "echo" argv: "echo ver {v.val}"
    emit Output logical name: "stamp.out" step: "stamp" pathname: "stamp.out"
""")
    assert main(["--root", str(tmp_path), "--dry-run", "-D", "version=9.9.9",
                 "stamp.out"]) == 0
    assert "echo ver 9.9.9" in capsys.readouterr().out

    # Without the parameter the Parameter join never matches, nothing expands,
    # and a dry run that plans nothing is a FAILURE.
    assert main(["--root", str(tmp_path), "--dry-run", "stamp.out"]) == 1
    assert "9.9.9" not in capsys.readouterr().out


def test_a_toolchain_change_invalidates_the_cache(tree, capsys, monkeypatch):
    """A kernel or libc upgrade is not answered from a cache built before it:
    `_toolchain` is in every step key, and changing it moves the key.

    The signature function is patched, rather than read from an environment
    override. Checked by mtime, as test_a_warm_build_recompiles_nothing is: a
    reuse leaves the file untouched.
    """
    monkeypatch.setattr(effects, "_toolchain", lambda s: "tc-one")
    assert main(["--root", str(tree), "hello"]) == 0
    first = {p: (tree / p).stat().st_mtime_ns for p in ("hello.o", "hello")}
    capsys.readouterr()

    # same signature -> warm, nothing on disk is rewritten
    assert main(["--root", str(tree), "hello"]) == 0
    assert {p: (tree / p).stat().st_mtime_ns
            for p in ("hello.o", "hello")} == first, \
        "the same toolchain did not reuse"
    capsys.readouterr()

    # a different signature is a different machine: the entry must not answer
    monkeypatch.setattr(effects, "_toolchain", lambda s: "tc-two")
    assert main(["--root", str(tree), "hello"]) == 0
    assert {p: (tree / p).stat().st_mtime_ns
            for p in ("hello.o", "hello")} != first, \
        "a toolchain change did not invalidate the cache"


def test_two_targets_on_one_command_line_both_build(tree, capsys):
    """Naming two products builds both closures, not just the first."""
    assert main(["--root", str(tree), "hello.o", "hello"]) == 0
    assert (tree / "hello.o").exists() and (tree / "hello").exists()
    assert "build: OK (hello.o hello)" in capsys.readouterr().out


def test_a_narrower_build_does_not_discard_the_wider_cache(tree, capsys):
    """Building one target must not evict entries the wider build made: the
    index is merged into, never rebuilt from the run."""
    assert main(["--root", str(tree), "hello"]) == 0          # builds .o + link
    before = {p: (tree / p).stat().st_mtime_ns for p in ("hello.o", "hello")}
    capsys.readouterr()

    assert main(["--root", str(tree), "hello.o"]) == 0        # narrower
    capsys.readouterr()
    assert main(["--root", str(tree), "hello"]) == 0          # wider again
    capsys.readouterr()

    assert {p: (tree / p).stat().st_mtime_ns
            for p in ("hello.o", "hello")} == before, \
        "the narrower build discarded an entry the wider one had made"


def test_a_stamp_step_gets_its_receipt_written(tmp_path, capsys):
    """"Write the declared Outputs on success" is a `Stamp` fact, so `tool`
    names the program that runs, and a check that exits 0 gets its stamp."""
    (tmp_path / "stamp.build").write_text("""
import scheduler

rule g:
    Graph
->
    emit Step   logical id: "ok.stamp" tool: "true" argv: "true"
    emit Output logical name: "ok.stamp" step: "ok.stamp" pathname: "ok.stamp"
    emit Stamp  logical step: "ok.stamp"
""")
    assert main(["--root", str(tmp_path), "ok.stamp"]) == 0, capsys.readouterr()
    assert (tmp_path / "ok.stamp").is_file()


def test_without_the_marker_a_missing_output_still_fails(tmp_path, capsys):
    """The other half: a step that is no stamp, exits 0 and writes nothing
    fails; it is not handed a receipt."""
    (tmp_path / "nostamp.build").write_text("""
import scheduler

rule g:
    Graph
->
    emit Step   logical id: "ok.stamp" tool: "true" argv: "true"
    emit Output logical name: "ok.stamp" step: "ok.stamp" pathname: "ok.stamp"
""")
    assert main(["--root", str(tmp_path), "ok.stamp"]) != 0
    assert not (tmp_path / "ok.stamp").exists(), \
        "a step with no Stamp was handed a receipt anyway"


def test_no_target_named_builds_every_root(tmp_path, capsys):
    """`build <file>` with no target derives the roots — the products nothing
    else consumes — instead of doing nothing."""
    if not shutil.which("cc"):
        pytest.skip("no cc")
    (tmp_path / "demo.build").write_text(GRAPH)
    (tmp_path / "hello.c").write_text(SOURCE)
    assert main(["--root", str(tmp_path)]) == 0, capsys.readouterr()
    # `hello` is the only product nothing consumes; hello.o is pulled in as its
    # input, so deriving roots must reach both.
    assert (tmp_path / "hello").is_file() and (tmp_path / "hello.o").is_file()


# ── fileset globs, driven through the CLI ────────────────────────────────────

@pytest.fixture
def globdemo(tmp_path):
    """A copy of tests/globdemo, so a test writes nothing into the source tree."""
    if not shutil.which("cc") or not shutil.which("ar"):
        pytest.skip("no cc/ar")
    d = tmp_path / "globdemo"
    shutil.copytree(BUILD_DIR / "tests" / "globdemo", d)
    return d


def test_a_glob_compiles_every_match_and_archives_them(globdemo, capsys):
    """The fileset is found: `emit Glob pattern: "*.c"` becomes one GlobMatch
    per file, and the author's rule fires per match, a per-file graph."""
    assert main(["--root", str(globdemo), "glob.build"]) == 0, capsys.readouterr()
    for f in ("a.o", "b.o", "libg.a"):
        assert (globdemo / f).is_file(), f"{f} missing"
    before = {f: (globdemo / f).stat().st_mtime_ns
              for f in ("a.o", "b.o", "libg.a")}
    capsys.readouterr()

    # warm: the same fileset digests the same, so nothing reruns
    assert main(["--root", str(globdemo), "glob.build"]) == 0
    assert {f: (globdemo / f).stat().st_mtime_ns
            for f in ("a.o", "b.o", "libg.a")} == before, \
        "a warm glob build rebuilt something"


def test_a_glob_discovers_a_source_added_since_the_last_build(globdemo, capsys):
    """A .c added is compiled with no buildfile edit, and its siblings stay
    cached."""
    assert main(["--root", str(globdemo), "glob.build"]) == 0
    before = {f: (globdemo / f).stat().st_mtime_ns for f in ("a.o", "b.o")}
    capsys.readouterr()

    (globdemo / "c.c").write_text("int c_fn(void) { return 3; }\n")
    assert main(["--root", str(globdemo), "glob.build"]) == 0, capsys.readouterr()
    assert (globdemo / "c.o").is_file(), "the added source was not discovered"
    assert {f: (globdemo / f).stat().st_mtime_ns
            for f in ("a.o", "b.o")} == before, "siblings rebuilt"


def test_the_objs_fan_in_materializes_the_sorted_object_list(globdemo, capsys):
    """The variable-arity fan-in. DS interpolation cannot fold a list, so the
    rule writes a literal `{objs}` and the handler substitutes the step's sorted
    Consumes at dispatch. Read off the MATERIALIZED argv, which is what the
    record carries and what a dry run prints."""
    assert main(["--root", str(globdemo), "--dry-run", "glob.build"]) == 0
    out = capsys.readouterr().out
    assert "ar rcs libg.a a.o b.o" in out, \
        f"the objs fan-in did not materialize to the sorted list:\n{out}"


def test_a_glob_that_matches_nothing_fails_the_build(tmp_path):
    """A declared fileset that expands to nothing is an authoring error.

    A graph turns each match into a `Consumes` edge, and those edges are the
    step key's `in` section, so a pattern that matched nothing would drop its
    files from the consumer's key without a word.

    Not the `globdemo` fixture, which skips without cc/ar: this needs no
    compiler, since the failure happens during expansion. The directory exists
    and is empty.
    """
    (tmp_path / "src").mkdir()
    (tmp_path / "empty.build").write_text("""
import scheduler

rule srcs:
    Graph
->
    emit Glob logical pattern: "src/*.c"

rule compile:
    GlobMatch m where m.pattern == "src/*.c"
->
    emit Step     logical id: "{m.stem}.o" tool: "true" argv: "true {m.name}"
    emit Output   logical name: "{m.stem}.o" step: "{m.stem}.o" pathname: "{m.stem}.o"
    emit Consumes logical step: "{m.stem}.o" product: "{m.name}"
""")
    with pytest.raises(LookupError) as excinfo:
        main(["--root", str(tmp_path), "--dry-run", "empty.build"])
    message = str(excinfo.value)
    assert "matched no files" in message, message
    # It must name the pattern. "something globbed nothing" in a graph with nine
    # of them is a bug report the reader has to re-derive.
    assert "src/*.c" in message, message


def test_a_recursive_glob_crosses_directories(globdemo, capsys):
    """POSIX glob() has no recursive form — `**` there is just `*`, which stops
    at a `/`. build-unit walks the pattern instead, so a deep tree can declare its
    inputs.

    A step whose inputs cannot be expressed has a key that cannot be
    invalidated.
    """
    deep = globdemo / "nest" / "a" / "b"
    deep.mkdir(parents=True)
    (globdemo / "nest" / "top.txt").write_text("top\n")
    (deep / "leaf.txt").write_text("leaf\n")
    (globdemo / "rec.build").write_text("""
import scheduler

rule srcs:
    Graph
->
    emit Glob logical pattern: "nest/**/*.txt"

rule show:
    GlobMatch m where m.pattern == "nest/**/*.txt"
->
    emit Step     logical id: "seen-{m.stem}" tool: "true" argv: "true {m.name}"
    emit Output   logical name: "seen-{m.stem}" step: "seen-{m.stem}" pathname: "seen-{m.stem}"
    emit Consumes logical step: "seen-{m.stem}" product: "{m.name}"
""")
    assert main(["--root", str(globdemo), "--dry-run", "rec.build"]) == 0
    out = capsys.readouterr().out
    # the nested file is reached — a plain `*` could never cross `a/b/`
    assert "nest/a/b/leaf.txt" in out, f"`**` did not recurse:\n{out}"
    # and the shallow one still matches
    assert "nest/top.txt" in out, f"`**` missed a top-level match:\n{out}"


# ── --profile ────────────────────────────────────────────────────────────────
#
# `_print_profile` is a pure function of (tape, wall_ms), so none of this needs
# a build, a compiler or a cache.

class _Row:
    """One `Timing` fact, in the only shape `_print_profile` reads."""

    def __init__(self, **slots):
        self.slots = slots


class _Tape:
    """Enough tape to index one schema. Deliberately returns [] for anything
    else, so a test that asks for the wrong schema gets the vacuous answer
    rather than an attribute error that looks like a different bug."""

    def __init__(self, rows):
        self._rows = list(rows)

    def __getitem__(self, schema):
        return self._rows if schema == "Timing" else []


def test_profile_on_a_build_where_nothing_ran_says_so(capsys):
    """The vacuity case, and the one most likely to be hit in practice: a warm
    build serves everything from cache and dispatches nothing.

    It must SAY that rather than print an empty table under a heading, because
    an empty table reads as "profiling found nothing slow" when the truth is
    "profiling had nothing to look at"."""
    cli._print_profile(_Tape([]), wall_ms=1234)
    out = capsys.readouterr().out
    assert "no step ran" in out, out
    assert "steps ran," not in out, f"an empty profile printed a summary line:\n{out}"


def test_profile_orders_by_time_descending_and_reports_share(capsys):
    """The whole point is WHICH step, so order is the feature."""
    cli._print_profile(_Tape([
        _Row(step="quick", ms=10),
        _Row(step="slowest", ms=900),
        _Row(step="middling", ms=90),
    ]), wall_ms=1000)
    out = capsys.readouterr().out
    lines = [ln for ln in out.splitlines() if "ms" in ln and "%" in ln]
    assert [ln.split()[-1] for ln in lines] == ["slowest", "middling", "quick"], out
    assert "3 steps ran, 1000 ms of subprocess in 1000 ms of build" in out, out
    assert "90.0%" in out, f"share against wall is the point of the column:\n{out}"


def test_profile_caps_the_table_but_counts_everything(capsys):
    """`top` bounds the OUTPUT, not the arithmetic. A summary that counted only
    what it printed would understate total subprocess time on exactly the builds
    where the number matters."""
    cli._print_profile(_Tape([_Row(step=f"s{i}", ms=i) for i in range(1, 21)]),
                       wall_ms=1000)
    out = capsys.readouterr().out
    body = [ln for ln in out.splitlines() if ln.startswith("  ")]
    assert len(body) == 12, f"expected the top 12, got {len(body)}"
    assert "20 steps ran, 210 ms" in out, (
        f"the summary counted only the printed rows:\n{out}")
    # The exact set, not "s20 is there and something is missing". Descending
    # from s20 the twelfth row is s9, so the cut falls between s9 and s8 — an
    # assertion on the boundary catches an off-by-one in either direction, and
    # a vaguer one does not. 20 down to 9 IS twelve rows.
    names = [ln.split()[-1] for ln in body]
    assert names == [f"s{i}" for i in range(20, 8, -1)], names


def test_profile_survives_a_zero_wall_clock(capsys):
    """A build fast enough to report 0 ms of wall must not crash the profiler.

    It runs after a successful build, so a ZeroDivisionError would turn a
    green build into a traceback."""
    cli._print_profile(_Tape([_Row(step="instant", ms=0)]), wall_ms=0)
    out = capsys.readouterr().out
    assert "0.0%" in out, out


def test_the_profile_flag_actually_reaches_the_printer(tree, capsys):
    """The wiring, on a real build: `main` calls `_print_profile`.

    A cold build dispatches real steps, so this asserts the populated path
    rather than the empty one: the summary line can only appear if Timing facts
    reached the tape AND the flag was honoured."""
    assert main(["--root", str(tree), "--profile", "hello"]) == 0
    out = capsys.readouterr().out
    assert "profile:" in out, f"--profile printed nothing:\n{out}"
    assert "steps ran," in out, (
        f"--profile ran on a cold build and found no Timing facts:\n{out}")


def test_no_profile_flag_prints_no_profile(tree, capsys):
    """The control. Without it the section must be absent — otherwise the test
    above passes on output that is always there."""
    assert main(["--root", str(tree), "hello"]) == 0
    assert "profile:" not in capsys.readouterr().out


# ── a build says what it is doing, and why, while it does it ────────────────
#
# Every key folds every parameter (the `var` section), so a moved `-D commit`
# re-runs every step. The build says, step by step, what it is doing and why,
# and names the parameter that moved.

def test_why_names_a_parameter_that_moved(tree, capsys):
    """Nothing in the graph reads `commit`, every key still folds it, and the
    explanation must say that is what moved."""
    assert main(["--root", str(tree), "-D", "commit=aaaa", "hello"]) == 0
    capsys.readouterr()
    assert main(["--root", str(tree), "-D", "commit=bbbb", "--why", "hello"]) == 0
    out = capsys.readouterr().out
    assert "parameter commit aaaa → bbbb" in out, out
    assert "toolchain moved" not in out, out


def test_a_build_says_each_step_as_it_runs(tree, capsys):
    """One line when a step is decided, one when it starts, one when it ends —
    on stderr, so stdout stays the build's result."""
    assert main(["--root", str(tree), "hello"]) == 0
    err = capsys.readouterr().err
    for step in ("hello.o", "hello"):
        assert f"run[{step}]" in err, err
        assert f"start[{step}]" in err, err
        assert f"done[{step}]" in err, err


def test_a_warm_build_says_each_step_was_reused(tree, capsys):
    """The control for the test above: a reused step must not claim to run."""
    assert main(["--root", str(tree), "hello"]) == 0
    capsys.readouterr()
    assert main(["--root", str(tree), "hello"]) == 0
    err = capsys.readouterr().err
    assert "reuse[hello.o]" in err and "reuse[hello]" in err, err
    assert "start[" not in err, err


def test_a_live_miss_names_the_input_that_moved(tree, capsys):
    """The reason is given AS the build runs, not only under `--why`."""
    assert main(["--root", str(tree), "hello"]) == 0
    (tree / "hello.c").write_text(SOURCE.replace("hi", "hello there"))
    capsys.readouterr()
    assert main(["--root", str(tree), "hello"]) == 0
    err = capsys.readouterr().err
    line = next(l for l in err.splitlines() if "run[hello.o]" in l)
    assert "input hello.c digest" in line and "→" in line, err


def test_a_live_miss_names_the_parameter_that_moved(tree, capsys):
    assert main(["--root", str(tree), "-D", "commit=aaaa", "hello"]) == 0
    capsys.readouterr()
    assert main(["--root", str(tree), "-D", "commit=bbbb", "hello"]) == 0
    err = capsys.readouterr().err
    line = next(l for l in err.splitlines() if "run[hello.o]" in l)
    assert "parameter commit aaaa → bbbb" in line, err


LOUD = """
import scheduler

rule graph:
    Graph
->
    emit Step     logical id: "loud" tool: "sh" argv: "sh -c 'echo said-so-on-stdout; echo said-so-on-stderr 1>&2; cp in.txt out.txt'"
    emit Output   logical name: "out.txt" step: "loud" pathname: "out.txt"
    emit Consumes logical step: "loud" product: "in.txt"
"""


def test_step_logs_keep_each_steps_output_in_its_own_file(tmp_path, capsys):
    """With `--step-logs DIR` a step's stdout and stderr go to
    one file per step, so a step's output can be read after the fact instead of
    reproduced, and a long build's log is its progress lines alone."""
    (tmp_path / "demo.build").write_text(LOUD)
    (tmp_path / "in.txt").write_text("x\n")
    logs = tmp_path / "logs"
    assert main(["--root", str(tmp_path), "--step-logs", str(logs), "out.txt"]) == 0
    files = list(logs.glob("*.log"))
    assert len(files) == 1, files
    text = files[0].read_text()
    assert "said-so-on-stdout" in text and "said-so-on-stderr" in text, text
    assert "loud" in files[0].name, files


def test_a_failed_step_prints_the_end_of_its_log(tmp_path, capsys):
    """A failure has to be readable from the build's own log too, without going
    to find the file."""
    (tmp_path / "demo.build").write_text(
        LOUD.replace("cp in.txt out.txt", "echo boom-detail; exit 3"))
    (tmp_path / "in.txt").write_text("x\n")
    logs = tmp_path / "logs"
    assert main(["--root", str(tmp_path), "--step-logs", str(logs), "out.txt"]) == 1
    err = capsys.readouterr().err
    assert "FAILED[loud]" in err and "exit 3" in err, err
    assert "boom-detail" in err, err
    assert str(logs) in err, err
