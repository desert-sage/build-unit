# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""A partner engine beside the build's: two engines, and what crosses between them.

A build's engine holds the build's facts and records them as the `.buildstate`; a
partner runs its own engine, holds its own facts and records its
own record. Neither reads the other's working memory. What one has that the other
needs a derivation of, it `publish`es (rules/partner.ds says what), and this carries
each published fact into the other engine BETWEEN pumps -- asserting into an engine
while it pumps is what the effect-handler cycle forbids -- and withdraws it there
when truth maintenance withdraws it at its source.

A published fact arrives in its source engine too (that is what `publish` is), so a
fact published twice under one identity -- two rules justifying it -- is asserted in
the other engine once, and withdrawn there only when the last of its sources is.

Nothing here knows what the facts mean. The build side's rules turn what arrives into
its own facts (scheduler.ds's partner_* rules); the partner's rules do the same.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable


class Side:
    """One engine's outbox: what it published, and what it withdrew."""

    __slots__ = ("engine", "_out", "_published", "_engine_set")

    def __init__(self, engine: Any) -> None:
        from pyds import IdentityRole
        self.engine = engine
        self._out: list[tuple[str, int, str, dict]] = []   # (op, source id, schema, slots)
        self._published: dict[int, tuple[str, dict]] = {}
        # Each schema's slots the engine sets itself (a logical fact's `ts`), read
        # HERE and not in `observe`: a stream callback may read `engine.facts` and
        # nothing else of the engine, and the schema table is fixed once loaded.
        self._engine_set: dict[str, frozenset[str]] = {
            name: frozenset(s.name for s in sc.slots if s.identity is IdentityRole.ENGINE)
            for name, sc in engine.schemas.items()}

    def observe(self, event: Any) -> None:
        """A stream callback: take `ActionPublish` and the withdrawal of a published
        fact. The published fact's slots are read here, while the event's callback
        runs -- a fact withdrawn later in the same pump would be gone by the time
        anything deferred looked.

        The slots carried are the fact's own, less any the engine sets itself (a
        logical fact's `ts`), which the other engine sets for its own copy."""
        from pyds import events
        match event:
            case events.ActionPublish():
                fid = int(event.fact_id)
                try:
                    f = self.engine.facts[event.fact_id]
                except KeyError:
                    return
                own = self._engine_set.get(f.schema, frozenset())
                slots = {k: v for k, v in f.slots.items() if k not in own}
                self._published[fid] = (f.schema, slots)
                self._out.append(("assert", fid, f.schema, slots))
            case events.FactRetract() if int(event.fact_id) in self._published:
                fid = int(event.fact_id)
                schema, slots = self._published.pop(fid)
                self._out.append(("retract", fid, schema, slots))

    def take(self) -> list[tuple[str, int, str, dict]]:
        out, self._out = self._out, []
        return out


class Inbox:
    """What has been carried into one engine: each fact once, however many sources."""

    __slots__ = ("engine", "_handles", "_count")

    def __init__(self, engine: Any) -> None:
        self.engine = engine
        self._handles: dict[tuple, Any] = {}
        self._count: dict[tuple, int] = {}

    def apply(self, ops: list[tuple[str, int, str, dict]]) -> int:
        n = 0
        for op, _fid, schema, slots in ops:
            ident = (schema, tuple(sorted(slots.items())))
            if op == "assert":
                self._count[ident] = self._count.get(ident, 0) + 1
                if self._count[ident] == 1:
                    self._handles[ident] = self.engine.assert_(schema, **slots)
                    n += 1
            else:
                left = self._count.get(ident, 0) - 1
                if left > 0:
                    self._count[ident] = left
                    continue
                self._count.pop(ident, None)
                fact_id = self._handles.pop(ident, None)
                if fact_id is not None:
                    try:
                        self.engine.retract(fact_id)
                    except KeyError:
                        pass            # already replaced by a same-key assert
                    n += 1
        return n


class Partner:
    """The build's session and a partner's, settled together.

    `step()` runs the partner to quiescence, carrying facts both ways as they are
    published, and says how many crossed; the build's loop keeps going while any do.
    `quiesce()` is the build's quiescence told to the partner -- `Quiescent` asserted
    into it, the harness's observation, as the build's own is -- and what the partner
    then concludes carried back. `tick`, if given, is called before the partner's
    engine does anything, so its record's clock reads the wall clock."""

    MOST = 10_000

    def __init__(self, build_session: Any, partner_session: Any,
                 tick: Callable[[], None] | None = None) -> None:
        self.build = build_session
        self.other = partner_session
        self.tick = tick or (lambda: None)
        self.build_side = Side(build_session.engine)
        self.other_side = Side(partner_session.engine)
        self.into_build = Inbox(build_session.engine)
        self.into_other = Inbox(partner_session.engine)

    def carry(self) -> tuple[int, int]:
        """Carry what each side has published into the other. (into the build, into the partner)."""
        self.tick()
        to_other = self.into_other.apply(self.build_side.take())
        to_build = self.into_build.apply(self.other_side.take())
        return to_build, to_other

    def step(self) -> int:
        """Settle the partner, carrying both ways. How many facts reached the build."""
        reached = 0
        for _ in range(self.MOST):
            to_build, to_other = self.carry()
            reached += to_build
            self.tick()
            self.other.engine.pump()
            drained = self.other.drain()
            to_build, more = self.carry()
            reached += to_build
            if not (to_other or drained or more):
                return reached
        raise RuntimeError("the partner engine did not settle")

    def quiesce(self) -> int:
        """The build is quiescent: tell the partner, and carry back what it concludes."""
        self.tick()
        self.other.engine.assert_("Quiescent", id="quiescent")
        return self.step()


# ── partners as plugins ──────────────────────────────────────────────────────
#
# build-unit names no partner. A partner is a separately installed package that
# says it is one through the `build_unit.partners` entry-point group; installed,
# it adds its own flags to `build` and, when they are given, runs beside the
# build. Not installed, `build` has none of its flags: the scheduler's partner
# rules derive nothing without a partner's facts, and nothing else here knows
# one could exist.
#
# The command line asks a plugin two things (`selected`, `start`), and the run it
# starts five (`open`, `join`, `begin`, `finish`, `close`), in the order the
# build reaches them. One partner at a time, because a session has one
# (`Session.partner`).

ENTRY_POINTS = "build_unit.partners"

# Where `partner.ds` ships: a partner's program imports it (`from partner import
# BuildStep`), so a partner compiles with this directory on its search path.
# The schemas in it are the contract between the two engines and are
# build-unit's, which is why they stay here when the partner is installed apart.
RULES_DIR = Path(__file__).resolve().parent / "rules"


class PartnerError(Exception):
    """A partner refusing the run, by name: a file of its that does not compile,
    a model it cannot take. The build stops before anything runs, saying this."""


class Run:
    """What a partner's run is asked, in the order a build asks it. The methods
    here are the contract and do nothing; a partner's run implements them all.

    `recorder` is the partner's own record (a `record.Recorder`), or None before
    `open`: a run that is discarded discards it too."""

    recorder: Any = None

    def open(self, directory: Any, beside: Any) -> Any:
        """Start the partner's record in `directory`, paired with the build's
        recorder `beside` it."""
        raise NotImplementedError

    def join(self, build_session: Any) -> Partner:
        """Beside the build's session; returns the `Partner` whose `build_side`
        the build's event stream feeds."""
        raise NotImplementedError

    def begin(self) -> None:
        """The graph is expanded: the partner says what it needs of the build.
        Raises `PartnerError` to refuse the build."""
        raise NotImplementedError

    def finish(self) -> None:
        """The build has run, however it ended. Idempotent."""
        raise NotImplementedError

    def close(self) -> Any:
        """Finish the partner's record. Idempotent; raises `RuntimeError` if the
        record could not be written whole."""
        raise NotImplementedError


class Plugin:
    """A partner, as `build` finds it: an entry point in `build_unit.partners`
    names an instance of this."""

    name = ""

    def add_arguments(self, parser: Any) -> None:
        """Add the partner's flags to `build`'s argument parser."""
        raise NotImplementedError

    def selected(self, args: Any) -> str | None:
        """None when this run did not ask for the partner. Otherwise the name the
        run is recorded under when the partner runs with no build file of its
        own (the name of the partner's file, so its record and the build's pair)."""
        raise NotImplementedError

    def start(self, args: Any, root: Any, search: list) -> Run:
        """The partner's run, compiled and ready. Raises `PartnerError`."""
        raise NotImplementedError


def plugins() -> list[Plugin]:
    """Every installed partner, by entry-point name. One that cannot be loaded
    is an installation fault, and says so: `build` does not run without a
    partner that is installed."""
    from importlib.metadata import entry_points
    out = []
    for ep in sorted(entry_points(group=ENTRY_POINTS), key=lambda e: e.name):
        try:
            out.append(ep.load())
        except Exception as e:                   # noqa: BLE001 -- said, then raised
            raise RuntimeError(f"build: the partner {ep.name!r} ({ep.value}) is "
                               f"installed but cannot be loaded: {e}") from e
    return out
