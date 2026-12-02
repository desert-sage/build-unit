# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""The carry — an output re-recorded at a new commit, with the proof, instead of
rebuilt.

A graph that passes its tree's revision as a parameter (`-D commit=<sha>`) keys
every step on it, because the configuration tag folds every `-D`. That is what
lets a record say which tree each output answers for, and it is kept. Its cost
is that a one-line fix anywhere moves the commit, and every step misses.

So when a step misses, and an entry exists that differs from its new key ONLY in
the revision, the entry may be **carried**: re-recorded under the new key,
without running the step, if all of these hold —

1. the entry's revision X is an ancestor of the build's revision Y;
2. `git diff --name-only X Y` touches none of the step's leaf inputs and none of
   the build's guards (`--carry-guard`, globs naming what no key folds — the
   definition of an image, the fleet's configuration);
3. the entry's outputs still verify on disk, as for any cache hit.

Every other key section is equal by construction (that is what "differs only in
the revision" means), so the declared inputs, the tool, the toolchain, the
environment and the placement are already the same. The diff check is the
explicit statement of that for the inputs, and the only check at all for the
guards.

A carry asserts the entry's outputs as `Cached` under the NEW key — so the
scheduler's `reuse` rule takes it like any hit — adds the entry to the index
under that key, and records `Provenance kind: "carry"` naming X, Y, the old key
and what was checked. The record for Y therefore accounts for every output under
Y's key: ran at Y, reused at Y, or carried from X with its proof.

A carry is asked for: without `--revision` nothing carries, and a build keys on
its `-D` values alone.
"""
from __future__ import annotations

import fnmatch
import json
import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import named_roots

# The revisions earlier builds here ran at, newest first. A carry looks for an
# entry at any of them, not only the last: a build that failed half way left its
# unfinished steps' newest entries at the revision before it.
HISTORY_FILE = "revisions.json"
KEEP = 20
# Each recorded revision's named-root refs, {revision: {name: ref}}: what
# a guard on a root (`--carry-guard @NAME/<glob>`) diffs against. A file of
# its own, beside the revision history.
ROOTS_FILE = "revision-roots.json"


@dataclass(frozen=True)
class Carried:
    """An entry that may move to the build's revision."""

    source: str          # the revision X it was built at
    key: str             # its key at X
    entries: tuple       # the verified cache entries
    changed: int         # how many paths the diff X..Y touched


class Carry:
    """One build's carry policy: which parameter is the revision, what guards
    it, and the revisions earlier builds here ran at."""

    def __init__(self, root: Path, name: str, guards: list[str],
                 state: Path, enabled: bool = True, roots=None) -> None:
        self.root = Path(root)
        self.name = name
        self.guards = list(guards)
        # A guard `@NAME/<glob>` is on named root NAME: split off here,
        # and checked against that root's own diff, never the build root's.
        self.roots = dict(roots or {})
        self.root_guards: list[tuple[str, str]] = []
        plain = []
        for g in self.guards:
            got = named_roots.split(g)
            if got is None:
                plain.append(g)
            else:
                self.root_guards.append(got)
        self._plain = plain
        self.roots_path = Path(state) / ROOTS_FILE
        self.root_refs: dict[str, dict[str, str]] = self._load_roots()
        # --no-carry: the policy is loaded and the revision recorded, and nothing
        # moves. A build that wants every step at its own revision still leaves
        # entries a later build may carry from.
        self.enabled = enabled
        self.path = Path(state) / HISTORY_FILE
        self.seen: list[str] = self._load()
        # (X, Y) -> (ancestor?, why not, changed paths). One git call per
        # candidate revision per build, not per step.
        self._rel: dict[tuple[str, str], tuple[bool, str, frozenset[str]]] = {}

    def _load(self) -> list[str]:
        try:
            raw = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return []
        return [r for r in raw if isinstance(r, str)] if isinstance(raw, list) else []

    def _load_roots(self) -> dict[str, dict[str, str]]:
        try:
            raw = json.loads(self.roots_path.read_text())
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        return {k: {n: r for n, r in v.items() if isinstance(r, str)}
                for k, v in raw.items() if isinstance(v, dict)}

    def record(self, revision: str) -> None:
        """Put this build's revision at the front of the history. Written at the
        start, atomically: a build that dies still leaves its entries findable.
        Beside it, the refs this build read its named roots at."""
        self.seen = [revision] + [r for r in self.seen if r != revision]
        self.seen = self.seen[:KEEP]
        _write_json(self.path, self.seen)
        if self.roots:
            self.root_refs[revision] = {n: r.ref for n, r in self.roots.items() if r.ref}
            self.root_refs = {k: v for k, v in self.root_refs.items() if k in self.seen}
            _write_json(self.roots_path, self.root_refs)

    def _git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(self.root), *args],
                              capture_output=True, text=True)

    def relation(self, x: str, y: str) -> tuple[bool, str, frozenset[str]]:
        """Whether X is an ancestor of Y, why not if not, and what X..Y changed."""
        if (x, y) in self._rel:
            return self._rel[(x, y)]
        anc = self._git("merge-base", "--is-ancestor", x, y)
        if anc.returncode == 1:
            got = (False, f"{_short(x)} is not an ancestor of {_short(y)}",
                   frozenset())
        elif anc.returncode != 0:
            got = (False, f"git cannot compare {_short(x)} with {_short(y)}: "
                          f"{anc.stderr.strip() or anc.returncode}", frozenset())
        else:
            diff = self._git("diff", "--name-only", x, y)
            if diff.returncode != 0:
                got = (False, f"git cannot diff {_short(x)}..{_short(y)}: "
                              f"{diff.stderr.strip()}", frozenset())
            else:
                got = (True, "", frozenset(l for l in diff.stdout.splitlines() if l))
        self._rel[(x, y)] = got
        return got

    def guarded(self, changed: frozenset[str]) -> list[str]:
        return sorted(p for p in changed
                      if any(fnmatch.fnmatchcase(p, g) for g in self._plain))

    def root_guarded(self, x: str) -> tuple[list[str], str]:
        """The files a guard on a named root names that moved between the ref
        that root was read at by the build at revision X and the ref it is read
        at now, as `@NAME/<path>`, and why not when it cannot be told.

        Cannot be told is a refusal: a guard says these files decide whether an
        output still answers, and an entry whose root ref was never recorded
        has nothing to compare them with."""
        hits: list[str] = []
        for name, glob in self.root_guards:
            r = self.roots.get(name)
            if r is None or not r.ref:
                return [], (f"--carry-guard @{name}/{glob} names a root this "
                            f"build does not read at a commit")
            then = self.root_refs.get(x, {}).get(name)
            if not then:
                return [], (f"the commit root {name} was read at for "
                            f"{_short(x)} is not recorded")
            if then == r.ref:
                continue
            diff = subprocess.run(["git", "-C", str(r.checkout), "diff",
                                   "--name-only", then, r.ref],
                                  capture_output=True, text=True)
            if diff.returncode != 0:
                return [], (f"git cannot diff root {name} "
                            f"{_short(then)}..{_short(r.ref)}: {diff.stderr.strip()}")
            hits += [f"@{name}/{p}" for p in diff.stdout.splitlines()
                     if p and fnmatch.fnmatchcase(p, glob)]
        return sorted(hits), ""


def _write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(value, fh)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _short(rev: str) -> str:
    return rev[:12]


def _leaf_paths(tape, step: str) -> set[str]:
    """The step's inputs that are sources — no step produces them — by the
    root-relative path they were hashed from."""
    out = set()
    for c in tape["Consumes"].where(step=step):
        name = c.slots.get("product", "")
        if tape["Output"].one(name=name) is not None:
            continue
        p = tape["Product"].one(name=name)
        path = (p.slots.get("pathname") or name) if p is not None else name
        out.add(path)
    return out


def find(session, cache, base: Path, step: str) -> tuple[Carried | None, str]:
    """An entry this step may carry from, or None and why not ("" when there is
    nothing to carry)."""
    from .effects import step_key, variant_tag      # effects imports this module
    carry = session.carry
    if carry is None or cache is None:
        return None, ""
    if not carry.enabled:
        return None, "--no-carry: nothing is carried, every miss runs at this revision"
    tape = session.tape
    params = {p.slots.get("name", ""): p.slots.get("val", "")
              for p in tape["Parameter"]}
    now = params.get(carry.name)
    if not now:
        return None, f"no -D {carry.name} was given, so there is nothing to carry across"
    for x in carry.seen:
        if x == now:
            continue
        old = step_key(session, step, tag=variant_tag({**params, carry.name: x}))
        if not old.cacheable:
            return None, ""
        entries = cache.verified(old.digest, base)
        if not entries:
            continue
        ok, why, changed = carry.relation(x, now)
        if not ok:
            return None, f"an entry built at {_short(x)} exists, but {why}"
        hits = carry.guarded(changed) + sorted(changed & _leaf_paths(tape, step))
        if carry.root_guards:
            more, why = carry.root_guarded(x)
            if why:
                return None, f"an entry built at {_short(x)} exists, but {why}"
            hits += more
        if hits:
            shown = ", ".join(hits[:5]) + (" …" if len(hits) > 5 else "")
            return None, (f"an entry built at {_short(x)} exists, but "
                          f"{_short(x)}..{_short(now)} changes {shown}")
        return Carried(source=x, key=old.digest, entries=tuple(entries),
                       changed=len(changed)), ""
    return None, ""


def apply(session, cache, step: str, key: str, got: Carried) -> None:
    """Re-record the entry under the new key, and say so in the record."""
    carry = session.carry
    now = next((p.slots.get("val", "") for p in session.tape["Parameter"]
                if p.slots.get("name", "") == carry.name), "")
    for e in got.entries:
        session.engine.assert_("Cached", name=e.name, step_key=key,
                               pathname=e.pathname, digest=e.digest)
    cache.put(key, got.entries)
    for attr, value in (("from", got.source), ("to", now), ("from_key", got.key),
                        ("checked", f"{got.changed} changed path(s); leaf inputs "
                                    f"and guards: {', '.join(carry.guards) or '(none)'}")):
        session.engine.assert_("Provenance", kind="carry", subject=step,
                               attr=attr, val=value)
