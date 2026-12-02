# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Where a step runs — resolution only; running it there is `remote.py`'s.

A step declares `require: "arm64 darwin clang21.0"`; `build.ini`'s `[caps]` says
which targets have those capabilities; this module answers "which target, then".
A step no target covers is `Unplaceable` and refused, never run locally in its
place: run elsewhere, it would build for the wrong machine without failing.

## The rule

A target is eligible when its capability set COVERS the step's require set —
superset, not equality, so a host that can do more is not disqualified. Among
eligible targets the choice is by digest of the step id, which is deterministic
(the same step lands on the same host across runs, so its cache entry is
findable) and spreads unrelated steps across a fleet.

`hashlib`, not `hash()`: Python's is salted per process, so it would place the
same step differently on every run and no remote cache entry would ever hit.

## That choice is the home target

The hash pick is what `Placement` says when a step is keyed. A remote step is
placed for real when it is ready to run (`SlotTable`): at home if its host has a
free slot, otherwise on the eligible host with the most free slots. The cache
does not care which — the key folds the eligible SET, and every output is
hashed on the coordinator — so following the load costs no cache hits.
"""
from __future__ import annotations

import configparser
import hashlib
import os
import threading
from pathlib import Path

# The target that is this machine. `build.ini` names it, never "no target":
# in a container, the machine is the container, not its host.
LOCAL = "localhost"
INI_ENV = "BUILD_INI"
INI_NAME = "build.ini"


def ini_path(root: Path) -> Path | None:
    """`$BUILD_INI`, then `./build.ini`, then `<root>/build.ini`. None if absent.

    The CWD comes before the build root: a build root is where the GRAPH is,
    and the fleet belongs to the repository, so a graph one directory down
    still finds the repository's `[caps]`.
    """
    env = os.environ.get(INI_ENV)
    if env and Path(env).is_file():
        return Path(env)
    for candidate in (Path.cwd() / INI_NAME, root / INI_NAME):
        if candidate.is_file():
            return candidate
    return None


def load_caps(root: Path) -> dict[str, frozenset[str]]:
    """`{target: capabilities}` from `[caps]`, or empty when there is no ini.

    Empty is not an error: a checkout with no fleet config builds as long as
    nothing in its graph requires anything. An empty map is never read as
    "everything is available here".
    """
    path = ini_path(root)
    if path is None:
        return {}
    # `=` only. configparser also splits on `:`, which a container row's image
    # tag carries (`alias|ds-musl:amd64-0123456789ab`), so the target keeps its
    # tag.
    cp = configparser.ConfigParser(interpolation=None,   # build.ini uses {root}/{ref}
                                   delimiters=("=",))
    try:
        cp.read(path, encoding="utf-8")
    except (configparser.Error, OSError):
        return {}
    if not cp.has_section("caps"):
        return {}
    return {target: frozenset(caps.split())
            for target, caps in cp.items("caps") if caps.split()}


def resolve(step: str, require: str, caps: dict[str, frozenset[str]]) -> str | None:
    """The target this step belongs on, or None when nothing covers it.

    An empty `require` is LOCAL — that is the common case and it must not depend
    on a config file existing.
    """
    wanted = frozenset(require.split())
    if not wanted:
        return LOCAL
    eligible = sorted(t for t, have in caps.items() if wanted <= have)
    if not eligible:
        return None
    return eligible[index(step, len(eligible))]


def index(step: str, n: int) -> int:
    """Which of `n` eligible targets this step picks. Deterministic across runs
    and processes; see the module docstring on why this cannot be `hash()`.

    Split out because eligibility is decided in the ruleset and the CHOICE
    here. `resolve` still answers the whole question for callers that hold
    a caps dict — the caps-policy tests do — while the handler joins `Eligible`
    facts and uses only this. One index function, so the two cannot disagree
    about where a step goes.
    """
    return int(hashlib.sha256(step.encode()).hexdigest()[:8], 16) % n


def shortfall(require: str, caps: dict[str, frozenset[str]]) -> dict[str, frozenset[str]]:
    """Per target that does NOT cover `require`, the tokens it lacks.

    `resolve` answers "where does this go"; this records, per target, what it
    lacked, so the record says what was missing where for an `Unplaceable`,
    and why the others lost for a `Placement`.

    A cap token in build.ini is a string nobody verifies: `resolve` matches
    `clang21.0` against a target that advertises `clang21.0` and never asks
    whether that compiler is there.

    Eligible targets are omitted: their shortfall is empty.
    """
    wanted = frozenset(require.split())
    if not wanted:
        return {}
    return {t: missing for t, have in caps.items()
            if (missing := wanted - have)}


def alias_of(target: str) -> str:
    """The ssh alias a target runs on: `amd64-box|build:latest` is
    amd64-box. (`remote.parse_target` says the same; this module cannot import
    remote, which imports it.)"""
    return target.partition("|")[0]


class SlotTable:
    """How many steps each host is running, and where the next one goes.

    A host has `slots[alias]` slots, 1 when `[slots]` does not name it. Every
    image on a host draws from that host's count:
    `amd64-box|build` and `amd64-box|musl` share amd64-box's slots,
    as they share its slot TREES (`remote.slot_root` is per alias).

    `acquire` decides AT DISPATCH, when the step is ready to run, not when it was
    keyed: among the step's eligible targets,

    1. its HOME target — `index(step, n)` over all of them — if that host has a
       free slot, so a step keeps landing where its trees and caches are warm;
    2. otherwise the target whose host has the most free slots, ties broken by
       `index` over the tied targets, so the choice is a function of the load;
    3. otherwise nothing is free: it waits, and is offered again whenever any
       slot is released.

    The slot is the LOWEST free number on the host, so a lightly loaded host
    keeps reusing slot 1's tree rather than syncing a new one.

    Thread-safe, because it is asked from the workers: a step is placed when a
    worker is ready to run it, and a slot is released the moment that work ends,
    so a step waiting for one wakes then rather than at the round's barrier.
    Harness state, like `session.synced`: the rules never see it.

    ## A slot can be BLOCKED

    A step that timed out and could not be reaped may still be running in its
    slot's tree. That slot is never handed out again in this build (`block`).
    The host's other slots carry on. A step whose every eligible slot is blocked cannot run
    anywhere, and `acquire` raises rather than wait for a slot that will never
    be released.
    """

    def __init__(self, slots: dict[str, int] | None = None) -> None:
        self._slots = {a: max(1, int(n)) for a, n in (slots or {}).items()}
        self._busy: dict[str, set[int]] = {}
        self._blocked: dict[str, dict[int, str]] = {}
        self._cond = threading.Condition()

    def size(self, alias: str) -> int:
        return self._slots.get(alias, 1)

    def _free(self, alias: str) -> int:
        return self.size(alias) - len(self._busy.get(alias, ()))

    def free(self, alias: str) -> int:
        """How many of `alias`'s slots nothing holds right now."""
        with self._cond:
            return self._free(alias)

    def in_use(self, alias: str) -> int:
        with self._cond:
            return len(self._busy.get(alias, ()))

    def choose(self, step: str, eligible: list[str]) -> str | None:
        """Where `step` would go now, or None if every eligible host is full."""
        with self._cond:
            return self._choose(step, eligible)

    def _choose(self, step: str, eligible: list[str]) -> str | None:
        targets = sorted(set(eligible))
        if not targets:
            return None
        home = targets[index(step, len(targets))]
        if self._free(alias_of(home)) > 0:
            return home
        open_ = [t for t in targets if self._free(alias_of(t)) > 0]
        if not open_:
            return None
        most = max(self._free(alias_of(t)) for t in open_)
        tied = [t for t in open_ if self._free(alias_of(t)) == most]
        return tied[index(step, len(tied))]

    def try_acquire(self, step: str, eligible: list[str]) -> tuple[str, int] | None:
        """Place `step` and hold a slot for it, if one is free now: (target,
        slot), or None. Never waits. Raises `SlotsBlocked` if every eligible
        slot is blocked, since none of them will ever be released.

        What a build's pipelined loop asks, on the main thread, before it gives
        a remote step a worker (`Session._offer`): a step that would only wait
        for a slot is kept back instead, so it cannot hold a worker that a step
        for an idle host needs."""
        if not eligible:
            raise ValueError(f"{step}: no eligible target to place it on")
        with self._cond:
            return self._take(step, eligible)

    def acquire(self, step: str, eligible: list[str]) -> tuple[str, int]:
        """`try_acquire`, waiting while every eligible host is full. For a
        caller that has no way to keep the step back: `drain`'s barrier, whose
        workers are its own."""
        if not eligible:
            raise ValueError(f"{step}: no eligible target to place it on")
        with self._cond:
            while (got := self._take(step, eligible)) is None:
                self._cond.wait()
            return got

    def _take(self, step: str, eligible: list[str]) -> tuple[str, int] | None:
        target = self._choose(step, eligible)
        if target is None:
            aliases = sorted({alias_of(t) for t in eligible})
            if all(len(self._blocked.get(a, {})) >= self.size(a) for a in aliases):
                why = "; ".join(f"{a} slot {n}: {r}"
                                for a in aliases
                                for n, r in sorted(self._blocked[a].items()))
                raise SlotsBlocked(
                    f"{step}: every slot it could run in is blocked by a step "
                    f"that could not be reaped — {why}")
            return None
        alias = alias_of(target)
        busy = self._busy.setdefault(alias, set())
        slot = min(n for n in range(1, self.size(alias) + 1) if n not in busy)
        busy.add(slot)
        return target, slot

    def release(self, alias: str, slot: int) -> None:
        with self._cond:
            if slot in self._blocked.get(alias, {}):
                return                     # blocked for the rest of the build
            self._busy.get(alias, set()).discard(slot)
            # ALL waiters: a freed slot on one host may be the one a step
            # eligible only there is waiting for, and waking one arbitrary waiter
            # could wake a step that cannot use it.
            self._cond.notify_all()

    def block(self, alias: str, slot: int, why: str) -> None:
        """Never hand `alias`'s `slot` out again in this build: a step
        that may still be running holds its tree. The slot stays busy."""
        with self._cond:
            self._busy.setdefault(alias, set()).add(slot)
            self._blocked.setdefault(alias, {})[slot] = why
            # Waiters re-check: a step whose last usable slot this was must
            # fail now rather than wait for a release that will not come.
            self._cond.notify_all()

    def blocked(self) -> dict[str, dict[int, str]]:
        """Every blocked slot, as {alias: {slot: why}}."""
        with self._cond:
            return {a: dict(s) for a, s in self._blocked.items() if s}


class SlotsBlocked(RuntimeError):
    """Every slot a step could run in is blocked by an unreaped step."""


def is_local(target: str) -> bool:
    """Can this process run the step itself?

    Only the bare local target. `localhost|ds-build:latest` names a docker
    session on this host, a transport this harness does not have: the right
    machine is not the right container.
    """
    return target in ("", LOCAL)
