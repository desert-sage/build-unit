# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""The fact tape — the engine's stream, mirrored into queryable rows.

"What does this step Consume?" could be a visitor callback and a linear scan
of working memory, open-coding the slot name at every site. Instead the stream
is consumed *once* and the mirror queried:

    for c in tape["Consumes"].where(step="a.o"):
        print(c.product)

**It configures itself from the loaded ruleset.** The schema table comes from
`Engine.schemas`, so the tape knows every schema and its slots without being
told. Nothing here names a schema; callers do.

**Rows are kept under each schema's own name** ([LIMP.13]:
`scheduler.Output` for a schema the program imports from the scheduler), which
is what the stream and a record carry. A caller spells the schemas the harness
knows by `NAME`, `tape["Output"]`, and `names` resolves that against this tape's
own schema table, so it reads the same however the program was built. `exact`
takes an own name as it is, for a caller walking `schemas()`.

**It keys on the `FactId`**, which the engine assigns once and never reuses, and
reads a fact's slots from `engine.facts` inside the event that names it — the
one engine call a callback may make.

The tape does not interpret facts: it has no idea what a `Step` is.
Meaning lives in the rules and in the handlers that act on them.
"""
from __future__ import annotations

from typing import Any, Iterator, Mapping


class Fact:
    """One live fact: its schema, its slots, and the id that identifies it.

    Slots are readable as attributes (`f.step`) for the common case and through
    `f.slots` when a name is computed or shadows one of ours.
    """

    __slots__ = ("schema", "slots", "fact_id")

    def __init__(self, schema: str, slots: Mapping[str, Any], fact_id: int) -> None:
        object.__setattr__(self, "schema", schema)
        object.__setattr__(self, "slots", dict(slots))
        object.__setattr__(self, "fact_id", fact_id)

    def __getattr__(self, name: str) -> Any:
        try:
            return self.slots[name]
        except KeyError:
            raise AttributeError(
                f"{self.schema} has no slot {name!r}; slots are "
                f"{sorted(self.slots)}") from None

    def __repr__(self) -> str:
        body = " ".join(f"{k}={v!r}" for k, v in sorted(self.slots.items()))
        return f"<{self.schema} {body}>"


def read_fact(engine: Any, fact_id: int) -> Fact | None:
    """The live fact `fact_id` names, as a tape row, or None if it is not live.

    The slots are copied out of the engine's snapshot, so the row outlives the
    engine: a tape built from a replay is read after its engine has closed."""
    try:
        f = engine.facts[fact_id]
    except KeyError:
        return None
    return Fact(f.schema, f.slots, int(f.id))


_UNHASHABLE = object()


def _key(value: Any) -> Any:
    """`value` as an index key: itself, or _UNHASHABLE for a list or mapping
    (a row holding one is checked against every lookup)."""
    try:
        hash(value)
    except TypeError:
        return _UNHASHABLE
    return value


class Relation:
    """The live rows of one schema. A view, not a copy — it reads the tape."""

    __slots__ = ("_schema", "_tape")

    def __init__(self, schema: str, tape: "Tape") -> None:
        self._schema = schema
        self._tape = tape

    def _live(self) -> dict[int, Fact]:
        return self._tape._by_schema.get(self._schema, {})

    def __iter__(self) -> Iterator[Fact]:
        # A snapshot: handlers assert while iterating, and mutating the mirror
        # mid-iteration would otherwise raise. The drain loop's whole shape is
        # "read the world, then change it".
        return iter(list(self._live().values()))

    def __len__(self) -> int:
        return len(self._live())

    def __bool__(self) -> bool:
        return bool(self._live())

    def where(self, **slots: Any) -> list[Fact]:
        """Rows whose named slots all equal the given values, in the tape's
        order.

        BY INDEX, NOT BY SCAN. A step's key looks up each of its inputs with
        `one(name=...)`, so a step with thousands of inputs over a tape of tens
        of thousands of facts must not scan per lookup. The first slot named is
        looked up in
        an index of this schema by that slot, built on first use and kept as
        facts come and go; the rest filter what it found."""
        if not slots:
            return list(self)
        first, value = next(iter(slots.items()))
        found = self._tape._lookup(self._schema, first, value)
        if found is None:                       # a value no index can hold
            found = list(self._live().values())
        return [f for f in found if all(f.slots.get(k) == v for k, v in slots.items())]

    def one(self, **slots: Any) -> Fact | None:
        """The single matching row, or None. Raises if the match is ambiguous —
        a caller asking `one()` has assumed an identity, and silently taking the
        first row would hide the moment that assumption stopped holding."""
        found = self.where(**slots)
        if len(found) > 1:
            raise LookupError(
                f"{self._schema}.one({slots}) matched {len(found)} rows: {found!r}")
        return found[0] if found else None

    def __repr__(self) -> str:
        return f"<Relation {self._schema} n={len(self)}>"


class Tape:
    """Mirrors an engine's fact stream. Attach before the first pump."""

    __slots__ = ("_by_schema", "_engine", "_index", "_names", "_order", "_rows",
                 "_schemas", "_seq")

    def __init__(self, engine: Any) -> None:
        self._engine = engine
        self._rows: dict[int, Fact] = {}
        # The same rows by schema, and the indexes `Relation.where` builds:
        # (schema, slot) -> slot value -> {fact id: Fact}. Kept with `_rows`
        # by `_put` and `_drop`, the only two places a row changes.
        self._by_schema: dict[str, dict[int, Fact]] = {}
        self._index: dict[tuple[str, str], dict[Any, dict[int, Fact]]] = {}
        # Each live row's place in `_rows`' order (a dict's: when its id was
        # last inserted), so an index's answer is put back in the tape's order.
        self._order: dict[int, int] = {}
        self._seq = 0
        self._schemas: dict[str, Any] | None = None
        self._names = None

    def _put(self, fact: Fact) -> None:
        fid = fact.fact_id
        old = self._rows.get(fid)
        if old is not None:                     # replaced in place, as a dict does
            self._unindex(old)
            if old.schema != fact.schema:
                self._by_schema[old.schema].pop(fid, None)
        else:
            self._seq += 1
            self._order[fid] = self._seq
        self._rows[fid] = fact
        self._by_schema.setdefault(fact.schema, {})[fid] = fact
        for (schema, slot), index in self._index.items():
            if schema == fact.schema:
                index.setdefault(_key(fact.slots.get(slot)), {})[fid] = fact

    def _drop(self, fid: int) -> None:
        fact = self._rows.pop(fid, None)
        if fact is None:
            return
        self._order.pop(fid, None)
        self._by_schema.get(fact.schema, {}).pop(fid, None)
        self._unindex(fact)

    def _unindex(self, fact: Fact) -> None:
        for (schema, slot), index in self._index.items():
            if schema == fact.schema:
                bucket = index.get(_key(fact.slots.get(slot)))
                if bucket is not None:
                    bucket.pop(fact.fact_id, None)

    def _lookup(self, schema: str, slot: str, value: Any) -> list[Fact] | None:
        """The rows of `schema` whose `slot` may equal `value`, in the tape's
        order; None if `value` cannot be a key (the caller scans)."""
        key = _key(value)
        if key is _UNHASHABLE:
            return None
        index = self._index.get((schema, slot))
        if index is None:
            index = self._index[(schema, slot)] = {}
            for fid, fact in self._by_schema.get(schema, {}).items():
                index.setdefault(_key(fact.slots.get(slot)), {})[fid] = fact
        # A row whose slot holds a list or a mapping is kept apart, and
        # checked against every value (the caller's filter decides).
        found = [*index.get(key, {}).values(), *index.get(_UNHASHABLE, {}).values()]
        if len(found) > 1:
            found.sort(key=lambda f: self._order[f.fact_id])
        return found

    # ---- the stream ----
    def attach(self) -> "Tape":
        self._engine.on_event = self._on_event
        return self

    def detach(self) -> None:
        self._engine.on_event = None

    def _on_event(self, ev: Any) -> None:
        """One `pyds.events` value. A fact that entered working memory, or whose
        mutable slots changed in place, is read and (re)put under its id; one
        that left is dropped. `ActionEmit` follows the `FactAssert` of the fact
        a rule emitted, so reading it again changes nothing, and reading it is
        what keeps the tape right if an engine ever reports one alone."""
        from pyds import events
        match ev:
            case events.FactRetract():
                self._drop(int(ev.fact_id))
            case events.FactAssert() | events.FactModify() | events.ActionEmit():
                fact = read_fact(self._engine, ev.fact_id)
                if fact is not None:
                    self._put(fact)
        return None

    def put(self, fact: Fact) -> None:
        """Put one row, replacing any under its id: how a tape is filled from a
        record rather than from a live engine (`record.read`)."""
        self._put(fact)

    def drop(self, fact_id: int) -> None:
        self._drop(fact_id)

    # ---- queries ----
    def __getitem__(self, schema: str) -> Relation:
        """The rows of a schema the harness spells by `NAME` (`"Output"`), or by
        its own name, which passes through."""
        return Relation(self.own(schema), self)

    def exact(self, schema: str) -> Relation:
        """The rows of the schema whose own name is `schema`, as `schemas()`
        lists it: no resolving."""
        return Relation(schema, self)

    def own(self, schema: str) -> str:
        """`schema` as this tape's program names it (`names.Names.own`), from
        the schema table — so a tape read from a record, whose engine has
        closed, resolves as it did while the engine ran."""
        if self._names is None:
            from .names import Names
            self._names = Names(self.schemas())
        return self._names.own(schema)

    def __len__(self) -> int:
        return len(self._rows)

    def schemas(self) -> dict[str, tuple[tuple[str, str], ...]]:
        """Every schema the loaded ruleset declares → its `(name, kind)` slots,
        the kind a `pyds.SlotType` member's name (`"STRING"`, `"INT"`), as the
        fact-stream codec names it.

        Read from the engine, cached after the first call: the schema table is
        fixed once the DSC is loaded. This is what lets the tape describe itself
        without a hand-maintained table — and what a handler registry can check
        the harness against.

        The tape does not index by identity key: `where()` indexes the slot a
        caller first names, on first use.
        """
        if self._schemas is None:
            self._schemas = {
                name: tuple((s.name, s.type.name) for s in sc.slots)
                for name, sc in self._engine.schemas.items()}
        return dict(self._schemas)
