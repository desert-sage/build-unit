# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""The record — one `.buildstate` per run, the account of how a tree was built.

**Not a cache.** `cache.py` is the mutable index consulted at random; this is the
ordered, append-only, replayable account of one run.

    <entry>.<iso8601>.buildstate

Exactly one per run. In CI — where every run is a fresh clone and nothing is
reused — that file is a complete, self-contained account of how the tree was
produced, so it serves as the build's attestation.

## The format

The contents are an **RFCS fact stream** — a DS-wide runtime format named for its
`FCST` header atom, the one `ds_rfcs_replay` and dsdb read. Only the extension is
build_unit's.

libds is pyds's one codec, so libds writes the record and libds reads it. `Engine.record` writes the engine's own
stream: what the harness asserted as `FactAssert`, what the rules emitted as
`FactEmit`, and what left as `FactRetract` or `FactWithdraw` ([RFCS.3.6]). An
identity update is a new `FactAssert` and a `FactWithdraw` of the fact it
superseded, never a change in place ([RFCS.6.7]), so the facts a record ends
with are the run's. `read` frames it with `pyds.atoms.iter_atoms` and has libds
type each body (`Engine.decode_fact_body`). build_unit writes no byte of it.

RFCS is a **stream** [RFCS.2.2]: a flat, forward-only sequence of atoms with no
outer container and nothing to back-patch. The record is opened before the first
fact and flushed after every atom. Nothing accumulates. A build that dies half
way, or is killed, therefore leaves an account of everything up to the failure.

## An account, read rather than replayed

Every fact the run held is in the record, the harness's inputs and the rules'
conclusions both, including the results of host-side effects (`cache.key`,
`exec.run`). That is what makes a record readable without running anything
(`read`): `--verdict`, `--why` and `--import-record` want the facts as they
were, and reading them needs no rule to fire again ([LFST.9.6]).
"""
from __future__ import annotations

import mmap
import time
from pathlib import Path
from typing import Any, Callable

SUFFIX = ".buildstate"


class Recorder:
    """Records one engine's run into one `.buildstate`, as it happens, through
    libds's own recorder (`Engine.record`)."""

    __slots__ = ("_engine", "_recording", "entry", "started", "millis", "path")

    def __init__(self, entry: str, engine: Any) -> None:
        self.entry = entry
        now = time.time()
        self.started = time.gmtime(now)
        self.millis = int(now % 1 * 1000)
        self.path: Path | None = None
        self._engine = engine
        self._recording: Any = None

    # ---- lifecycle ----
    def open(self, directory: Path) -> Path:
        """Create the record and write its header, BEFORE the run starts.

        The record streams, so the file cannot be named at the end: by then
        most of it has already been written.

        **Never onto an existing name.** The timestamp has millisecond
        resolution and still cannot be trusted to be unique: two builds of the
        same entrypoint can start inside one millisecond, and opening the
        second onto the first's name with `open(…, "wb")` would destroy the
        account of a completed run.
        """
        d = Path(directory)
        d.mkdir(parents=True, exist_ok=True)
        self.path = _unused(d, self.filename())
        # Flushed after every atom, so a reader -- a CI job after its runner
        # kills a build, a person reading which step was running -- finds every
        # atom the run got to, not the ones a buffer let out.
        import pyds
        try:
            self._recording = self._engine.record(self.path, flush=True)
        except (pyds.Error, OSError) as e:
            raise RuntimeError(f"the record {self.path} could not be started: "
                               f"libds's recorder could not write its header ({e})") from e
        return self.path

    def close(self) -> Path | None:
        """Stop recording and close the file. Idempotent, so a failing build
        can close on the way out without checking whether it got that far.

        Raises `RuntimeError`, after stopping, if libds's recorder could not
        encode or write everything: the record is then not the account it
        claims to be, and a record with a hole is a failed build rather than a
        quiet one. A write refused while the run goes on fails sooner: flushed
        after every atom, it fails the engine call whose atom it was."""
        recording, self._recording = self._recording, None
        if recording is not None:
            import pyds
            try:
                recording.close()
            except (pyds.Error, OSError) as e:
                raise RuntimeError(
                    f"the record {self.path} is incomplete: libds's recorder "
                    f"could not write it whole ({e})") from e
        return self.path

    def __enter__(self) -> "Recorder":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    # ---- description ----
    def filename(self) -> str:
        """`<entry>.<iso8601>.buildstate` — dated, so each run leaves its own.

        Basic ISO 8601 UTC: lexically sortable, which is what makes "the newest
        prior record" a string comparison rather than a stat of every candidate.

        Milliseconds: `build a && build b` can complete both inside one second,
        and two runs that agree on the name are one run that lost its record.
        Zero-padded, so lexical order
        stays chronological — `.123Z` must not sort after `.9Z`.
        """
        stamp = time.strftime("%Y%m%dT%H%M%S", self.started)
        return f"{self.entry}.{stamp}.{self.millis:03d}Z{SUFFIX}"


def _unused(directory: Path, name: str) -> Path:
    """`directory/name`, or the first free `…~2`, `…~3` variant.

    A record must never open onto an existing one: the writer truncates, so a
    name collision would destroy a completed run's account. Milliseconds
    make this rare, not impossible.

    `~` and not `-`, because `latest()` is a string comparison: `~` (0x7E) sorts
    after `.` (0x2E), so the later run still sorts later. A `-` suffix would
    make the newer record look older.
    """
    p = directory / name
    if not p.exists():
        return p
    stem = name[:-len(SUFFIX)] if name.endswith(SUFFIX) else name
    for n in range(2, 1000):
        p = directory / f"{stem}~{n}{SUFFIX}"
        if not p.exists():
            return p
    raise OSError(f"cannot find a free record name for {name!r} in {directory}")


class Read:
    """What a record says: the facts it ends with, and what it was written by.

    `tape` holds every fact live at the record's end, as the run that wrote it
    had it. `when` maps the id of every fact the record wrote, live at the end
    or not, to the engine clock it was last written at. `header_verified` says whether the record names the artefact it
    was read against (its `dsc_hash`); `counts` is how many of each fact atom
    were read, and `tail_bytes` what was left of a last atom cut short, as a
    record of a run that died mid-write is."""

    __slots__ = ("tape", "when", "header_verified", "counts", "tail_bytes")

    def __init__(self, tape: Any, when: dict[int, int], header_verified: bool,
                 counts: dict[str, int], tail_bytes: int) -> None:
        self.tape, self.when = tape, when
        self.header_verified, self.counts = header_verified, counts
        self.tail_bytes = tail_bytes


def read(record: Path, dsc: bytes) -> Read:
    """Read a record's facts, without an engine running anything.

    The one way anything here reads a past run — `--verdict`, `--why`,
    `--import-record`, `--replay` and Wey's reader all come through it, so "what
    a record says" has a single implementation rather than several that can
    disagree.

    The record is read through libds's own framing (`pyds.atoms.iter_atoms`),
    from a map of the file, so a record of a real build is never held in memory
    whole. A last atom cut short ends the reading rather than failing it
    ([RFCS.19.2]): a build that died half way left an account up to where it
    died.

    Each fact body is typed by libds against the artefact's schema of its name
    (`Engine.decode_fact_body`), which reads the body's fields by position. So
    a schema is read only where the record's own announcement of it
    ([RFCS.5.1]) is the artefact's slot for slot, name, kind and nullability
    alike; a fact of a schema whose shape has moved since, or that the
    artefact no longer declares, is passed over rather than typed by the wrong
    shape. `--why` reads the previous run against this run's artefact, and says
    nothing about what changed shape.

    A record written by another DS series is refused, as libds refuses one
    ([LDET.1.10]): its atoms are not this reader's to interpret.

    `dsc` is loaded into an engine to know its schemas and its `dsc_hash`, and
    to type the bodies; nothing in the tape points back at it.
    """
    import pyds
    from pyds import AtomKind
    from pyds.atoms import iter_atoms

    from .tape import Fact, Tape

    when: dict[int, int] = {}
    counts = {"asserts": 0, "retracts": 0}
    header_verified = False
    end = 0
    with pyds.Engine() as eng:
        eng.load_dsc(dsc)
        expected = eng.session_header.dsc_hash
        series = _series(eng.session_header.ds_version)
        known = {name: _shape(sc) for name, sc in eng.schemas.items()}
        tape = Tape(eng)
        tape.schemas()
        # Each schema's slots as the record announces them, and, once a fact
        # of it is met, whether those are the artefact's.
        announced: dict[str, list[tuple[str, str, bool]]] = {}
        readable: dict[str, bool] = {}
        with Path(record).open("rb") as fh:
            size = fh.seek(0, 2)
            if size == 0:
                raise ValueError(f"{Path(record).name} is empty")
            with mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as mm:
                for i, atom in enumerate(iter_atoms(mm, partial=True)):
                    end = atom.end
                    kind = atom.kind
                    if i == 0:
                        if kind is not AtomKind.STREAM_HEADER:
                            raise ValueError(f"{Path(record).name} is not a fact "
                                             f"stream: its first atom is {kind!r}")
                        header = atom.message()
                        if _series(header.ds_version) != series:
                            raise ValueError(
                                f"{Path(record).name} was written by DS "
                                f"{header.ds_version!r}, and this reader takes "
                                f"only its own series, {series}* ([LDET.1.10])")
                        header_verified = bytes(header.dsc_hash) == expected
                    elif kind is AtomKind.SLOT:
                        s = atom.message()
                        announced.setdefault(s.schema_name, []).append(
                            (s.slot_name, _slot_kind(s), s.nullable))
                        readable.pop(s.schema_name, None)
                    elif kind is AtomKind.FACT_ASSERT or kind is AtomKind.FACT_EMIT:
                        m = atom.message()
                        name = m.schema_name
                        ok = readable.get(name)
                        if ok is None:
                            ok = readable[name] = _readable(
                                known.get(name), announced.get(name))
                        if not ok:
                            continue
                        # A fact id is libds's, assigned once and never reused,
                        # so it is the tape's; an identity update arrives as a
                        # new id and a withdrawal of the old one.
                        fid = m.fact_id
                        tape.put(Fact(name, eng.decode_fact_body(name, m.fact), fid))
                        when[fid] = m.clock_ns
                        counts["asserts"] += 1
                    elif kind is AtomKind.FACT_RETRACT or kind is AtomKind.FACT_WITHDRAW:
                        tape.drop(atom.message().fact_id)
                        counts["retracts"] += 1
    tape._engine = None
    return Read(tape, when, header_verified, counts, size - end)


def _shape(schema: Any) -> tuple[tuple[str, str, bool], ...] | None:
    """A schema's slots as `(name, kind, nullable)`, the kind a `pyds.SlotType`
    member's name; None for a schema libds will not type a body of, one with a
    fact-reference slot, whose recorded handle means something only to the
    stream's own reader ([RFCS.6.3])."""
    slots = tuple((s.name, s.type.name, s.nullable) for s in schema.slots)
    return None if any(kind == "SCHEMA" for _, kind, _ in slots) else slots


def _slot_kind(slot: Any) -> str:
    """A `Slot` atom's kind named as `pyds.SlotType` names it: `SLOT_KIND_INT`
    is `INT`."""
    kind = slot.DESCRIPTOR.fields_by_name["kind"].enum_type
    return kind.values_by_number[slot.kind].name.removeprefix("SLOT_KIND_")


def _readable(known: tuple | None, announced: list | None) -> bool:
    """Whether a schema's facts can be typed by the artefact: it declares the
    schema, the schema has no fact-reference slot, and the record announced it
    with exactly those slots, or not at all."""
    return known is not None and (announced is None or tuple(announced) == known)


def _series(version: str) -> str:
    """`<major>.<minor>.` of a DS version: what a reader matches a stream's
    version against ([LDET.1.10]), a string prefix and no ordering."""
    major, _, rest = (version or "").partition(".")
    minor = rest.partition(".")[0]
    return f"{major}.{minor}."


def replay(record: Path, dsc: bytes):
    """A past run's tape: `read(record, dsc).tape`."""
    return read(record, dsc).tape


def latest(directory: Path, entry: str, suffix: str = SUFFIX) -> Path | None:
    """The newest prior record for an entrypoint, by name.

    Lexical, not mtime: the timestamp is in the filename precisely so this does
    not depend on filesystem metadata that a checkout or a copy would reset.
    """
    d = Path(directory)
    if not d.is_dir():
        return None
    candidates = sorted(p for p in d.iterdir()
                        if p.name.startswith(f"{entry}.") and p.name.endswith(suffix))
    return candidates[-1] if candidates else None


def fan_out(*observers: Callable[[Any], None]) -> Callable[[Any], None]:
    """One stream callback feeding several consumers.

    `Engine.on_event` holds exactly one function, and the tape and a partner
    engine (`partner.py`) both want every event. The record is not among them:
    libds's recorder hears the engine's stream on its own (`Engine.record`).
    """
    def deliver(event: Any) -> None:
        for obs in observers:
            obs(event)
        return None
    return deliver
