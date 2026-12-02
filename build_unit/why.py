# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""`--why` and `--check` — the two questions the keyed index can answer.

Over the keyed index, why a step ran is a query. The reason has four shapes,
each computed from what the harness holds.

    build --why hello
      hello.o        ran      input hello.c digest 3f2a… → 9c81…
      hello          reused   key e19c… unchanged, outputs verified in place
      flash-A0.stamp ran      effect: external — never cacheable
      render docs/…  ran      UNCACHEABLE: declares no Consumes

`effect: external` and a key miss are opposite answers to the same question —
one says "this can never be cached", the other says "something you edited
invalidated it".

**The UNCACHEABLE line.** A step that declares no inputs is never cached, so it
runs every time; this line names each one.

`--check` exits non-zero when any step declares no `Consumes`. It and the
UNCACHEABLE line are the same code; only the exit status differs.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .effects import step_key

# Enough of a digest to recognise, not so much that a line wraps. The full value
# is in the record; this is for reading.
SHORT = 8


def _short(digest: str) -> str:
    return f"{digest[:SHORT]}…" if digest else "?"


def uncacheable(tape) -> list[str]:
    """Every step in the graph that declares no `Consumes`, external excluded.

    A pure graph query — no keys, no hashing, no demand closure — so `--check`
    covers the whole graph, not only the targets' closure, once it has
    expanded.

    `effect: external` is exempt: such a step states that its result is not a
    function of its inputs (flashing a board, whose state is not in the key).
    """
    declares = {c.slots.get("step", "") for c in tape["Consumes"]}
    return sorted(s.slots.get("id", "") for s in tape["Step"]
                  if s.slots.get("id", "") not in declares
                  and s.slots.get("effect", "") != "external")


def check(tape) -> tuple[int, list[str]]:
    """`--check` — (exit status, lines to print)."""
    bad = uncacheable(tape)
    total = len(tape["Step"])
    if not bad:
        return 0, [f"check: OK — all {total} step(s) declare their inputs"]
    lines = [f"check: {len(bad)} of {total} step(s) declare no Consumes, so "
             f"nothing you edit can invalidate them and they re-run every time:"]
    lines += [f"  {name}" for name in bad]
    lines.append("check: declare each one's inputs, or mark it "
                 "`effect: \"external\"` if its result genuinely is not a "
                 "function of them.")
    return 1, lines


def explain(session, cache, root: Path, steps, prior=None) -> list[str]:
    """`--why` — one line per step in the demand closure.

    ## The cascade

    A step key folds its inputs' digests, so a downstream step cannot be keyed
    until its upstream inputs are Products, and when `--why` runs only the
    leaves have been hashed.

    So this walks the closure to a fixpoint, deciding each step once its inputs
    are decided, as the scheduler would: a hit asserts the cached outputs as
    Products, so the next step down keys against the digests a build would
    see, and a miss marks that step's outputs as going to be rebuilt, so the
    next step down says that: "it reran because hello.o will be rebuilt
    because hello.c changed".

    Nothing is pumped, so asserting those Products cannot start a build.

    `prior` is the previous run's tape, or None. The key cannot be inverted, so
    naming the input that moved needs the digests the last run saw. Without
    one the verdicts are less specific, and the output says so.
    """
    tape = session.tape
    before = Prior.of(prior)

    verdicts: dict[str, str] = {}
    rebuilt: set[str] = set()          # products a step decided to run will write
    remaining = set(steps)
    while remaining:
        ready = [s for s in sorted(remaining) if _inputs_known(tape, s, rebuilt)]
        if not ready:
            # Nothing can be decided and work is left: the closure is stuck on an
            # input that is neither a source nor produced. Reported per step,
            # not raised.
            for s in sorted(remaining):
                verdicts[s] = "?        blocked: an input is neither a source " \
                              "nor produced by any step"
            break
        for step in ready:
            remaining.discard(step)
            verdicts[step], hit = _verdict(session, cache, root, step, before,
                                           rebuilt)
            if hit:
                for e in hit:
                    session.engine.assert_("Product", name=e.name,
                                           pathname=e.pathname, digest=e.digest)
            else:
                rebuilt |= {o.name for o in tape["Output"].where(step=step)}

    width = max((len(s) for s in verdicts), default=0)
    lines = []
    for s in sorted(verdicts):
        lines.append(f"  {s:<{width}}  {verdicts[s]}")
        # WHY this step is in the build at all, read from the closure's own
        # record (`NeededStep.needed_by`) rather than recomputed here. "Why did
        # this rebuild" is answered below by the input digests; this is the
        # other question, "why is this step here", asked first when a build is
        # bigger than expected.
        needed = tape["NeededStep"].one(step=s)
        puller = (needed.slots.get("needed_by") or "") if needed else ""
        if puller:
            lines.append(f"  {'':<{width}}    needed by {puller}")
        elif needed is not None:
            lines.append(f"  {'':<{width}}    needed: produces what you asked for")
        # What the step declares it reads, under the verdict that depended on
        # it: the key folds them, the closure walks them, the cache decides on
        # them.
        #
        # An empty input set reads `(no declared inputs)`: a glob that matched
        # nothing emits no Consumes and fails nothing.
        inputs = sorted(c.slots.get("product", "")
                        for c in tape["Consumes"].where(step=s))
        if not inputs:
            lines.append(f"  {'':<{width}}    (no declared inputs)")
        for name in inputs:
            lines.append(f"  {'':<{width}}    <- {name}")
    # On `was`, not on `prior is None`: a record that replays into no Product
    # facts is just as useless for naming a moved input, and reporting "first
    # run" for a first run while saying nothing for an empty one would hide the
    # more interesting case: a prior record that replays clean and carries
    # nothing.
    if before is None or not before.products:
        lines.append("  (no usable prior digests, so a miss cannot name which "
                     "input moved — first run of this graph here?)")
    return lines


def _inputs_known(tape, step: str, rebuilt: set[str]) -> bool:
    """Every declared input is either a Product already or known to be coming."""
    return all(tape["Product"].one(name=c.slots.get("product", "")) is not None
               or c.slots.get("product", "") in rebuilt
               for c in tape["Consumes"].where(step=step))


def _verdict(session, cache, root: Path, step: str, before: "Prior | None",
             rebuilt: set[str]):
    """(the line, the cache entries on a hit or None). The four shapes, ordered
    so each is unambiguous."""
    tape = session.tape
    s = tape["Step"].one(id=step)
    if s is None:
        return "?        no such step", None
    if s.slots.get("effect", "") == "external":
        return "ran      effect: external — never cacheable", None

    # An input that is about to be rebuilt has no digest yet, so there is no key
    # to compute and nothing to look up: the answer is the cascade's.
    upstream = sorted(c.slots.get("product", "")
                      for c in tape["Consumes"].where(step=step)
                      if c.slots.get("product", "") in rebuilt)
    if upstream:
        return ("ran      input " + ", ".join(upstream)
                + (" is" if len(upstream) == 1 else " are") + " being rebuilt"), None

    key = step_key(session, step)
    if not key.cacheable:
        return f"ran      UNCACHEABLE: {key.reason}", None
    entries = cache.verified(key.digest, root) if cache is not None else None
    if entries:
        return (f"reused   key {_short(key.digest)} unchanged, outputs "
                "verified in place"), entries
    refused = ""
    if getattr(session, "carry", None) is not None and key.cacheable:
        # Asked, never applied: `--why` reports what a build would do and
        # writes nothing, so the entry is not moved into the index here.
        from .carry import find
        got, refused = find(session, cache, root, step)
        if got is not None:
            return (f"carried  from {got.source[:12]}: only the revision moved, "
                    f"and the diff touches none of its inputs or guards"), got.entries
    why = miss_reason(session, cache, root, step, key, before)
    return "ran      " + (f"{why}; {refused}" if refused else why), None


class Prior:
    """The previous run of this graph, read once: its products, its parameters,
    and per step what it consumed and how its key was made up.

    The key cannot be inverted, so naming what moved needs what the last run
    saw. Every reason below is a comparison against this.
    """

    __slots__ = ("products", "params", "_tape")

    def __init__(self, tape: Any) -> None:
        self._tape = tape
        self.products = {p.slots.get("name", ""): p.slots.get("digest", "")
                         for p in tape["Product"]}
        self.params = {p.slots.get("name", ""): p.slots.get("val", "")
                       for p in tape["Parameter"]}

    @classmethod
    def of(cls, tape: Any) -> "Prior | None":
        return None if tape is None else cls(tape)

    def parts(self, step: str) -> dict[str, str]:
        """The step's key sections in that run: kind → digest of its bytes."""
        return {kp.slots.get("kind", ""): kp.slots.get("digest", "")
                for kp in self._tape["KeyPart"].where(step=step)}

    def consumes(self, step: str) -> set[str]:
        return {c.slots.get("product", "")
                for c in self._tape["Consumes"].where(step=step)}


# What each key section covers, in words, for a section that moved.
_SECTION = {
    "argv": "its command changed",
    "tool": "its tool changed",
    "tc": "the toolchain changed (kernel, libc or engine)",
    "env": "its environment changed",
    "cap": "what it captures changed",
    "img": "the coordinator's image changed",
    "place": "where it may run changed (its require, or the images of the "
             "targets eligible for it)",
    "wd": "its working directory changed",
    "out": "its declared outputs changed",
    "sig": "the verification demanded of its inputs changed",
}


def miss_reason(session, cache, root: Path, step: str, key,
                before: Prior | None) -> str:
    """Why a step that is about to run was not reused, as specifically as the
    previous run allows.

    The step key is folded from named sections, and every run records each
    section's digest (`KeyPart`). So the reason is a comparison: which sections
    differ from the last run's, and within the two that carry names — the
    inputs and the parameters — which ones.

    The parameters are the case that needs this. A graph that never reads
    `commit` still keys on it, because the configuration tag folds every `-D`,
    so a miss on `commit` alone is named as that and not as a moved argv, tool
    or toolchain.
    """
    if not key.cacheable:
        return f"UNCACHEABLE: {key.reason}"
    stale = cache.unverified(key.digest, root) if cache is not None else None
    if stale:
        return (f"key {_short(key.digest)} is in the index, but {stale} no "
                "longer matches it on disk")
    if before is None:
        return (f"key {_short(key.digest)} is not in the index, and there is no "
                "earlier run here to compare it with")
    was = before.parts(step)
    if not was:
        return ("not keyed in the previous run here (a new step, or outside "
                "that run's closure)")
    # Only sections the previous run recorded: a record from before a section
    # existed says nothing about it, which is not the same as it having moved.
    moved = [kind for kind, digest in key.parts
             if kind in was and was[kind] != digest]
    if not moved:
        return (f"same key {_short(key.digest)} as the previous run, which left "
                "no entry for it (it failed, or did not finish)")
    return "; ".join(_section_moved(session.tape, step, kind, before)
                     for kind in moved)


def _section_moved(tape, step: str, kind: str, before: Prior) -> str:
    if kind == "in":
        moved = _moved_inputs(tape, step, before.products)
        now = {c.slots.get("product", "") for c in tape["Consumes"].where(step=step)}
        moved += [f"input {name} is no longer declared"
                  for name in sorted(before.consumes(step) - now)]
        return "; ".join(moved) or "its inputs changed"
    if kind == "var":
        now = {p.slots.get("name", ""): p.slots.get("val", "")
               for p in tape["Parameter"]}
        return "; ".join(_moved_params(before.params, now)) or \
            "its configuration tag changed"
    return _SECTION.get(kind, f"key section {kind} changed")


def _moved_params(was: dict[str, str], now: dict[str, str]) -> list[str]:
    out = []
    for name in sorted(set(was) | set(now)):
        a, b = was.get(name), now.get(name)
        if a == b:
            continue
        if a is None:
            out.append(f"parameter {name} is new ({_value(b or '')})")
        elif b is None:
            out.append(f"parameter {name} was dropped (was {_value(a)})")
        else:
            out.append(f"parameter {name} {_value(a)} → {_value(b)}")
    return out


def _value(v: str) -> str:
    return v if len(v) <= 16 else f"{v[:12]}…"


def _moved_inputs(tape, step: str, was: dict[str, str]) -> list[str]:
    """Declared inputs whose digest differs from the previous run's."""
    out = []
    for c in tape["Consumes"].where(step=step):
        name = c.slots.get("product", "")
        p = tape["Product"].one(name=name)
        now = p.slots.get("digest", "") if p is not None else ""
        before = was.get(name)
        if before is None:
            out.append(f"input {name} is new")
        elif before != now:
            out.append(f"input {name} digest {_short(before)} → {_short(now)}")
    return out


def prior_tape(record: Path | None, dsc: bytes) -> Any:
    """The previous run's tape, or None if there is no readable prior record.

    Unreadable is None, not an error: `--why` is a diagnostic.
    """
    if record is None:
        return None
    from .record import replay
    try:
        return replay(record, dsc)
    except Exception:                            # noqa: BLE001 — diagnostic only
        return None
