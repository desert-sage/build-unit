# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""The record — one .buildstate per run, written as the run happens.

libds writes it (`Engine.record`) and libds reads it: `record.read` frames it
with `pyds.atoms.iter_atoms`, which is libds's `ds_pbf_next_atom`, and has libds
type each fact body (`Engine.decode_fact_body`). build_unit chooses where the
record goes, when it starts and stops, and which facts a reader takes from it.
The tests check that what libds wrote, libds reads back as the run's facts.
"""
import sys
from pathlib import Path

import pytest

pyds = pytest.importorskip("pyds")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit import Tape                                        # noqa: E402
from build_unit.record import SUFFIX, Recorder, latest, read       # noqa: E402

SRC = """use default

schema Src scope logical:
    obj: String key
    src: String mutable

schema Obj scope logical:
    obj: String key

rule derive:
    Src s
->
    emit Obj logical obj: s.obj
"""


def _recorded(tmp_path, **facts):
    """Run a tiny session into a record; return (engine, recorder, path)."""
    eng = pyds.from_source(SRC)
    rec = Recorder("demo.build", eng)
    path = rec.open(tmp_path)
    for obj, src in facts.items():
        eng.assert_("Src", obj=obj, src=src)
    eng.pump()
    return eng, rec, path


def _closed(eng, rec):
    try:
        rec.close()
    finally:
        eng.close()


# ── the acceptance test ─────────────────────────────────────────────────────

def test_a_record_reads_back_against_its_ruleset(tmp_path):
    """What reads a record (`--replay`, `--verdict`, `--why`,
    `--import-record`) gets the run back: the facts it ended with, and a header
    naming the ruleset that wrote it."""
    eng, rec, path = _recorded(tmp_path, a_o="a.c")
    _closed(eng, rec)
    got = read(path, pyds.compile(SRC))
    assert got.header_verified
    assert got.counts["asserts"] >= 1, got.counts
    assert [f.src for f in got.tape["Src"].where(obj="a_o")] == ["a.c"]
    assert got.tail_bytes == 0


def test_a_fact_the_rules_derived_reads_back(tmp_path):
    """The rules' conclusions are recorded as `FactEmit`, not `FactAssert`
    ([RFCS.3.6]). A reader that took only the asserts would get the harness's
    inputs back and lose every fact the scheduler derived: `BuildOk`,
    `Cached`, `CaseFailed`, everything `--verdict` and `--why` read."""
    eng, rec, path = _recorded(tmp_path, a_o="a.c")
    _closed(eng, rec)
    got = read(path, pyds.compile(SRC))
    assert [f.obj for f in got.tape["Obj"]] == ["a_o"]


def test_an_identity_update_reads_back_as_the_fact_it_became(tmp_path):
    """A logical fact re-asserted with a mutable slot changed is a new
    `FactAssert` and a `FactWithdraw` of the one it superseded ([RFCS.6.7]).
    The record must end with the second value only: one row, not two, and not
    the first."""
    eng, rec, path = _recorded(tmp_path, a_o="a.c")
    try:
        eng.assert_("Src", obj="a_o", src="b.c")
        eng.pump()
    finally:
        _closed(eng, rec)
    got = read(path, pyds.compile(SRC))
    assert [f.src for f in got.tape["Src"]] == ["b.c"]


def test_a_record_read_against_another_ruleset_is_not_verified(tmp_path):
    """The header is what binds a record to its ruleset. A different one still
    reads the facts of every schema it declares as the record did, and says the
    record is not its own."""
    eng, rec, path = _recorded(tmp_path, a_o="a.c")
    _closed(eng, rec)
    other = pyds.compile(SRC + "\nschema Other scope logical:\n    k: String key\n")
    got = read(path, other)
    assert not got.header_verified
    assert [f.src for f in got.tape["Src"]] == ["a.c"]


def test_a_schema_whose_shape_moved_is_passed_over_not_mistyped(tmp_path):
    """A body is typed by position against the artefact's schema. Read against
    a graph whose `Src` gained a slot ahead of `src`, the recorded `src` would
    come back as the new slot's value, so `Src` is not read at all; `Obj`,
    whose shape is the same, still is."""
    eng, rec, path = _recorded(tmp_path, a_o="a.c")
    _closed(eng, rec)
    moved = pyds.compile(SRC.replace(
        "    obj: String key\n    src: String mutable\n",
        "    obj: String key\n    lang: String mutable\n    src: String mutable\n"))
    got = read(path, moved)
    assert list(got.tape["Src"]) == []
    assert [f.obj for f in got.tape["Obj"]] == ["a_o"]


def test_a_retracted_fact_reads_back_gone(tmp_path):
    """`FactRetract` joins its `FactAssert` by fact_id: a retracted fact is
    absent from what the record reads back."""
    eng, rec, path = _recorded(tmp_path, a_o="a.c")
    try:
        fid = eng.assert_("Src", obj="b.o", src="b.c")
        eng.pump()
        eng.retract(fid)
        eng.pump()
    finally:
        _closed(eng, rec)
    got = read(path, pyds.compile(SRC))
    assert got.header_verified
    assert got.counts["retracts"] >= 1, got.counts
    assert [f.obj for f in got.tape["Src"]] == ["a_o"]


def test_a_record_cut_short_reads_to_its_last_whole_atom(tmp_path):
    """A build that dies mid-write leaves a record whose last atom is partial
    ([RFCS.19.2]); the reader returns the account up to there."""
    eng, rec, path = _recorded(tmp_path, a_o="a.c")
    try:
        eng.assert_("Src", obj="b.o", src="b.c")
        eng.pump()
    finally:
        _closed(eng, rec)
    cut = tmp_path / "cut" / path.name
    cut.parent.mkdir()
    cut.write_bytes(path.read_bytes()[:-3])
    got = read(cut, pyds.compile(SRC))
    assert got.tail_bytes > 0
    assert "a_o" in [f.obj for f in got.tape["Src"]]


def test_a_record_that_cannot_be_written_whole_fails_the_build(tmp_path, monkeypatch):
    """A record that cannot be written whole fails the build.
    `/dev/full` refuses every write with ENOSPC. Flushed after every atom, the
    first atom it refuses fails the engine call that produced it, which is the
    build's own call; a failure at the header or at the close is the
    recorder's `RuntimeError`."""
    assert Path("/dev/full").exists(), "the negative fixture needs /dev/full"
    import build_unit.record as record
    monkeypatch.setattr(record, "_unused", lambda _d, _n: Path("/dev/full"))
    eng = pyds.from_source(SRC)
    rec = Recorder("demo.build", eng)
    try:
        with pytest.raises((RuntimeError, pyds.Error), match="record"):
            rec.open(tmp_path)
            eng.assert_("Src", obj="a_o", src="a.c")
            eng.pump()
            rec.close()
    finally:
        eng.close()


def test_the_stream_starts_with_a_header_naming_its_ruleset(tmp_path):
    """RFCS.4.1 — the header atom comes first, and carries the dsc_hash that
    binds the record to the ruleset that produced it."""
    eng, rec, path = _recorded(tmp_path, a_o="a.c")
    try:
        expected = eng.session_header.dsc_hash
    finally:
        _closed(eng, rec)
    from pyds import AtomKind
    from pyds.atoms import iter_atoms
    first = next(iter_atoms(path.read_bytes()))
    assert first.kind is AtomKind.STREAM_HEADER
    assert bytes(first.message().dsc_hash) == expected and expected


# ── what build_unit owns ────────────────────────────────────────────────────

def test_atoms_reach_the_file_as_they_happen(tmp_path):
    """RFCS is a stream [RFCS.2.2]: an atom is in the file when its event
    returns, before close(), so a build that dies or is killed half way leaves
    the account up to there."""
    eng, rec, path = _recorded(tmp_path, a_o="a.c")
    try:
        from pyds import AtomKind
        from pyds.atoms import iter_atoms
        kinds = [a.kind for a in iter_atoms(path.read_bytes(), partial=True)]
        assert AtomKind.FACT_ASSERT in kinds and AtomKind.FACT_EMIT in kinds, kinds
    finally:
        _closed(eng, rec)


def test_the_record_and_the_tape_both_hear_every_event(tmp_path):
    """The recorder is libds's and takes the engine's stream on its own; the
    tape is the stream callback's. Neither may cost the other an event."""
    with pyds.from_source(SRC) as eng:
        tape = Tape(eng).attach()
        rec = Recorder("demo.build", eng)
        path = rec.open(tmp_path)
        eng.assert_("Src", obj="a.o", src="a.c")
        eng.pump()
        rec.close()
        assert [f.obj for f in tape["Src"]] == ["a.o"]
        assert [f.obj for f in tape["Obj"]] == ["a.o"]
    got = read(path, pyds.compile(SRC))
    assert [f.obj for f in got.tape["Src"]] == ["a.o"]


def test_the_filename_is_entry_dated_and_lexically_sortable():
    """The timestamp is in the name, so the newest prior record is found by
    comparing names, not by mtime, which a checkout resets."""
    with pyds.from_source(SRC) as eng:
        name = Recorder("libds.build", eng).filename()
    assert name.startswith("libds.build.") and name.endswith(SUFFIX)
    # `<entry>.<YYYYmmddTHHMMSS>.<mmm>Z.buildstate` — the millisecond field is
    # its own dot-separated component, so the stamp is the last two.
    date, millis = name[:-len(SUFFIX)].split(".")[-2:]
    assert len(date) == 15 and date[8] == "T", name
    assert len(millis) == 4 and millis.endswith("Z") and millis[:3].isdigit(), name


def test_open_creates_the_directory_and_writes_one_file_per_run(tmp_path):
    eng = pyds.from_source(SRC)
    rec = Recorder("demo.build", eng)
    try:
        out = rec.open(tmp_path / "sub")
        eng.assert_("Src", obj="a.o", src="a.c")
        eng.pump()
    finally:
        _closed(eng, rec)
    assert out.is_file() and out.name.endswith(SUFFIX)
    assert len(list((tmp_path / "sub").iterdir())) == 1
    # Identified through the reader, not by bytes at a fixed offset: the wire
    # carries a field number behind a variable-width prefix ([RFCS.19.1]).
    from pyds import AtomKind
    from pyds.atoms import iter_atoms
    assert next(iter_atoms(out.read_bytes())).kind is AtomKind.STREAM_HEADER


def test_close_is_idempotent(tmp_path):
    """A failing build closes on the way out without first checking how far it
    got."""
    eng = pyds.from_source(SRC)
    rec = Recorder("demo.build", eng)
    try:
        rec.open(tmp_path)
        assert rec.close() == rec.close()
    finally:
        eng.close()


def test_latest_finds_the_newest_by_name(tmp_path):
    for stamp in ("20260101T000000Z", "20260727T120000Z", "20260301T000000Z"):
        (tmp_path / f"demo.build.{stamp}{SUFFIX}").write_text("")
    (tmp_path / f"other.build.20261231T000000Z{SUFFIX}").write_text("")
    found = latest(tmp_path, "demo.build")
    assert found is not None and "20260727T120000Z" in found.name


def test_latest_is_none_when_there_is_no_prior_run(tmp_path):
    assert latest(tmp_path, "demo.build") is None
    assert latest(tmp_path / "nope", "demo.build") is None


def test_a_record_never_opens_onto_an_existing_one(tmp_path):
    """A name already taken gets a suffix: libds creates the record or
    truncates it, so a collision would overwrite a completed run's account."""
    from build_unit.record import _unused
    name = f"demo.build.20260728T101500.123Z{SUFFIX}"
    assert _unused(tmp_path, name).name == name          # free: unchanged

    (tmp_path / name).write_bytes(b"an earlier run")
    second = _unused(tmp_path, name)
    assert second.name != name and not second.exists()
    assert (tmp_path / name).read_bytes() == b"an earlier run"


def test_the_collision_name_still_sorts_last(tmp_path):
    """`latest()` is a string comparison, so the uniquifying suffix sorts
    after the name it avoids (`-`, 0x2D, would sort before `.`, 0x2E)."""
    from build_unit.record import _unused
    name = f"demo.build.20260728T101500.123Z{SUFFIX}"
    (tmp_path / name).write_bytes(b"")
    second = _unused(tmp_path, name)
    (tmp_path / second.name).write_bytes(b"")
    assert sorted([name, second.name])[-1] == second.name


def test_the_millisecond_stamp_is_zero_padded():
    """`.9Z` does not sort after `.123Z`: lexical order is chronological
    within a second."""
    rec = Recorder("demo.build", None)
    rec.millis = 9
    assert ".009Z" in rec.filename()
