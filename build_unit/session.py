# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""The session — an engine, its tape, and the effect-handler cycle.

    call → capture → handle → assert → re-pump

The rules `call` during a pump; the calls are captured, serviced *after* the pump
returns (never mutating working memory mid-pump), and the results re-enter as
facts. Repeat until nothing is left to do. That loop is the whole harness; every
other thing it does is a handler hanging off it.

A Session is a handler's world, and a handler receives it as its first
argument.

Quiescence is the one thing only this loop can know — no calls issued, nothing in
flight — so it is asserted as a fact and the *diagnosis* is left to the
rules. A stuck build then explains itself in the record rather than in a log line
that scrolled past.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Any, Callable

from . import names
from .handlers import Registry
from .progress import Progress
from .tape import Tape


class Stalled(RuntimeError):
    """The loop went quiescent with work outstanding. The rules say why."""


@dataclass(frozen=True, slots=True)
class Deferred:
    """A handler's answer when the slow part of its effect can run off-thread.

    Two halves:

    * `work()` runs in a worker thread. It may not touch the engine, the tape
      or the session: working memory is mutated from one thread only. It runs
      a subprocess and returns what happened.
    * `apply(result)` runs on the MAIN thread and asserts the facts: after every
      sibling has finished under `drain`'s barrier, or at the first pump
      boundary after its own work ends under `run`'s pipelining.

    `key` orders the applies that land together. It is the step id.

    `claim`, if given, runs on the MAIN thread before `run`'s pipelined loop
    gives the work a worker, and says whether it may start now: True once it
    holds what it needs (a remote step, its host's slot), False to be kept back
    and offered again when a step finishes. A step that would only wait for a
    slot must not wait inside a worker: the pool is `--jobs` wide, and a full
    host's waiters would hold the workers an idle host's steps need. `drain`'s
    barrier does not call it; there `work` must get what it needs itself.
    """

    key: str
    work: Callable[[], Any]
    apply: Callable[[Any], None]
    claim: Callable[[], bool] | None = None


def _guard(d: Deferred) -> Any:
    """Run one `work`, turning any escape into a value its `apply` will see.

    A worker thread raising would otherwise take the whole build down through
    `Future.result()`, losing every sibling's result — including the ones that
    succeeded — and leaving the record with a `Dispatched` and no `StepResult`
    for each. The exception becomes data instead, and the apply reports it as
    the step failure it is.
    """
    try:
        return d.work()
    except BaseException as e:                   # noqa: BLE001 — reported, not raised
        return e


class Session:
    """One engine, driven to quiescence.

    Construct, `attach()`, seed facts, then `run()`.
    """

    __slots__ = ("engine", "tape", "registry", "_calls", "_logs", "rounds",
                 "uncacheable", "errors_out", "jobs", "variant", "plan", "caps",
                 "synced", "slot_of", "fleet", "partner", "progress", "prior",
                 "carry", "roots", "synced_roots", "protect", "halted", "_pool",
                 "_inflight", "_parked", "host_resources", "prepared")

    def __init__(self, engine: Any, registry: Registry, *, jobs: int = 1,
                 variant: str = "") -> None:
        # Asserted into by the names the harness spells (`assert_("Graph")`),
        # which `names` turns into this program's own names (`scheduler.Graph`,
        # [LIMP.13]). An engine already wrapped is kept as it is.
        self.engine = names.wrap(engine)
        self.registry = registry
        # This build's configuration tag — "" for a default build.
        # Handlers read it here rather than off the tape because they need it on
        # every output of every step; the matching `Variant` FACT is what puts it
        # in the record, so a replayed run can still say which configuration it
        # was. Same split as `Quiescent`: the harness knows it, the record keeps
        # it.
        self.variant = variant
        # How many deferred effects may be in flight at once. The default is 1
        # — see `drain` for why it is not the CPU count.
        self.jobs = max(1, int(jobs))
        self.tape = Tape(self.engine)
        # A deque drained with popleft, never rebound. `set_call_callback` binds
        # the bound method of the object it is given, so replacing the queue with
        # a fresh one silently orphans the callback and every later call lands
        # somewhere nothing reads.
        self._calls: deque[dict] = deque()
        self._logs: list[dict] = []
        self.rounds = 0
        # Effects report findings here rather than printing them: a step whose
        # key nothing can invalidate, and a step that exited 0 without producing
        # what it declared. Printed as they happen, the second one — the failure
        # contract — would be indistinguishable from build noise. Collected, the
        # caller decides.
        self.uncacheable: list[tuple[str, str]] = []
        self.errors_out: list[str] = []
        # `--dry-run`'s output: (step, materialized argv) in DISPATCH order,
        # appended by the simulating `exec.run`. A list rather than a print,
        # because the order is the product here — a captured command stream is
        # executed as a script.
        self.plan: list[tuple[str, str]] = []
        # build.ini's [caps], read on the first placement and kept — the file does
        # not change mid-build and re-reading it per step would put a stat in
        # the hot path. None means "not looked at yet"; {} means "looked, and
        # there is no fleet config", which are different answers.
        self.caps: dict[str, frozenset[str]] | None = None
        # (ssh-alias, slot, ref) whose slot tree this build has already synced.
        # `[repo] sync` ends in `reset --hard` + `clean -qfdx` and a slot's tree
        # is SHARED by every step that runs in it, so syncing per step would
        # delete what the previous step produced — a version stamp a wheel step
        # needs, an archive a later step links. Making the tree be the ref under
        # test is a property of the build, so it happens once per slot.
        #
        # Lives on the session rather than in remote.py because it is build
        # state, and a module-level cache would leak across builds in the same
        # process — which is exactly how a test suite would see one build's
        # sync satisfy another's.
        #
        # Keyed by slot because a sync wipes one slot's tree and no other.
        self.synced: set[tuple[str, int, str]] = set()
        # (alias, root name, ref) whose host copy this build has synced.
        self.synced_roots: set[tuple[str, str, str]] = set()
        # alias -> `jobs.Resources`, read on the host by the first placed step
        # there whose recipe says `{jobs}`. Per build, as `synced` is.
        self.host_resources: dict = {}
        # target -> (exit, what it said) for each container target this build
        # has prepared with `[docker] prepare`: once per build per target,
        # by the first step placed there. Per build, as `synced` is.
        self.prepared: dict[str, tuple[int, str]] = {}
        # step -> (alias, slot) for every step that RAN in a slot in this build.
        # `staged_inputs` asks it whether a consumed product is already
        # in the consumer's tree; a step a cache hit satisfied has no entry, so
        # its product is always staged from the coordinator.
        self.slot_of: dict[str, tuple[str, int]] = {}
        # The fleet's slots in use, and where a ready remote step goes
        # (`placement.SlotTable`). Made from build.ini's
        # `[slots]` by the first remote step; None until then, so a build with
        # no remote step never reads the section.
        self.fleet = None
        # A partner engine beside this one (partner.py), or None: settled with it
        # every round, so what either publishes reaches the other before the
        # build decides it is quiescent.
        self.partner = None
        # Live progress lines (progress.py). Off unless the CLI turns it on, so a
        # session built by a test or a library caller prints nothing.
        self.progress = Progress(enabled=False)
        # The previous run of this graph, as a `why.Prior`, or None. What turns
        # a progress line's "the key missed" into "you edited hello.c".
        self.prior = None
        # The carry policy (carry.py), or None when the build names no revision.
        self.carry = None
        # The named source roots build.ini declares (named_roots.py): name ->
        # `named_roots.Root`. Empty for a build with none, which reads one tree.
        self.roots: dict = {}
        # `--protect` globs: an output matching one may be reused or carried,
        # never rebuilt. `halted` names the step that was refused, after which
        # nothing more is dispatched.
        self.protect: list[str] = []
        self.halted: str | None = None
        # `run`'s workers and the steps they are running. The pool lives for
        # one `run`; a Future maps to the Deferred whose `apply` it will feed.
        self._pool = None
        self._inflight: dict[Any, Deferred] = {}
        # Steps whose `claim` said not yet (a remote step whose every eligible
        # host is full), oldest first; offered again whenever a step finishes.
        self._parked: list[Deferred] = []

    # ---- lifecycle ----
    def attach(self) -> "Session":
        """Wire the engine's callbacks. Before the first pump.

        A call arrives as `set_call_callback`'s request -- `service`, and
        `args`, each kwarg by name -- and is queued untouched. A log arrives as
        a `pyds.events.LogEvent` and is kept as the plain record every reader
        of `logs` takes: `level`, `category`, `message`.
        """
        self.tape.attach()
        self.engine.set_call_callback(self._calls.append)
        self.engine.on_log = self._log
        return self

    def _log(self, ev: Any) -> None:
        self._logs.append({"level": str(ev.level), "category": ev.category,
                           "message": ev.message})

    def close(self) -> None:
        self._stop_pool(wait=False)
        self.engine.close()

    def __enter__(self) -> "Session":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ---- the effect-handler cycle ----
    def drain(self) -> int:
        """Service every captured call. Returns how many were handled.

        Draining happens BETWEEN pumps: a handler asserts facts, and asserting
        into working memory while the engine is pumping is the one thing the
        effect-handler cycle forbids.

        ## Concurrency and determinism

        A handler may hand back a `Deferred` instead of asserting: its `work`
        runs in a thread, its `apply` runs here. Every deferred effect in a
        round is started, ALL of them are waited for, and then they are applied
        in canonical key order.

        Concurrency does not cost byte-determinism with a round barrier:
        *which* calls are in a round is decided by the pump, not by wall-clock,
        and the apply order is sorted — so the recorded stream is identical at
        any `--jobs`. What the barrier costs is pipelining, not determinism: a
        round takes as long as its slowest member.

        ## `jobs` defaults to 1

        A graph that is not input-complete declares only the dependencies its
        ordering needs and relies on the shared working tree for the rest, so
        independent steps on one host race in it. A graph that is safe
        declares it, `emit Concurrent logical id: "graph"`, and gets
        `CONCURRENT_JOBS` lanes; any other runs one step at a time.

        `--jobs N` overrides, and `--serial` forces one. Whole-graph safety is
        coarse; per-step safety would need hermetic sandboxes, which build-unit
        does not have.

        ## `drain` keeps the barrier; `run` pipelines

        This method settles everything it started before it returns, and every
        caller that drains directly — a partner's settle, a partner's own
        engine, the glob pass before the closure — relies on that. The build's
        own loop does not use it at `--jobs > 1`: `run` keeps steps in flight
        across pumps (`_advance`), because a round lasting as long as its
        slowest member makes a fleet serial in practice.
        """
        n = 0
        deferred: list[Deferred] = []
        while self._calls:
            req = self._calls.popleft()
            got = self.registry.dispatch(self, req.get("service", ""),
                                         req.get("args"))
            n += 1
            if isinstance(got, Deferred):
                deferred.append(got)
        if deferred:
            self._settle(deferred)
        return n

    def _settle(self, items: list[Deferred]) -> None:
        """Run every deferred `work`, then apply the results in key order."""
        width = min(self.jobs, len(items))
        if width <= 1:
            done = [(d, _guard(d)) for d in items]
        else:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=width) as pool:
                futures = [(d, pool.submit(_guard, d)) for d in items]
                # `.result()` on every future before applying anything: the
                # barrier is what makes the apply order canonical rather than
                # completion order.
                done = [(d, f.result()) for d, f in futures]
        for d, result in sorted(done, key=lambda pair: pair[0].key):
            d.apply(result)

    def run(self, *, max_rounds: int = 100_000) -> "Session":
        """Pump and drain until quiescent, then say so.

        `max_rounds` is a runaway guard, not a schedule: a graph that needs more
        rounds than this is looping, and fails.

        At `--jobs > 1` the drain is PIPELINED (`_advance`): quiescence then
        also needs nothing in flight, and a pass that has no calls to service
        waits for the next step to finish instead of declaring the build done.
        """
        try:
            for _ in range(max_rounds):
                self.rounds += 1
                self.engine.pump()
                crossed = self.partner.step() if self.partner is not None else 0
                handled = self._advance() if self.jobs > 1 else self.drain()
                if (handled == 0 and crossed == 0 and not self._inflight
                        and not self._parked):
                    return self.quiesce()
            raise Stalled(f"still working after {max_rounds} rounds — the graph is looping")
        except BaseException:
            # Whatever stopped the build, nothing more is started; what is
            # already running is left to finish or to its own timeout.
            self._stop_pool(wait=False)
            raise
        finally:
            self._stop_pool(wait=True)

    # ---- pipelined completion ----
    def _advance(self) -> int:
        """One pass of the pipelined loop: service every captured call, start
        every step it returns, and apply every step that has finished. How many
        calls and completions it handled.

        A step's result applies at the first pump boundary after its work ends,
        and whatever it made Ready is dispatched on the next pass, without
        waiting for siblings still running. A pass with no call to service and
        steps in flight blocks until one finishes: nothing else can make
        progress.

        Determinism of outcome, not of order: the
        record is written in the order things happened, so two runs need not be
        byte-identical; the same inputs still give the same Products, digests,
        Done and failure verdicts at any width and any completion order.
        `drain`'s barrier, which buys byte-identical records, is still what a
        build at `--jobs 1` uses.
        """
        n = 0
        while self._calls:
            req = self._calls.popleft()
            got = self.registry.dispatch(self, req.get("service", ""),
                                         req.get("args"))
            n += 1
            if isinstance(got, Deferred):
                self._offer(got)
        if self._parked and not self._inflight:
            # Nothing running can free what the parked steps wait for. One more
            # offer settles whether that is a race with a release just made or a
            # slot nothing holds, which is a harness bug and said as one.
            self._unpark()
            if self._parked and not self._inflight:
                raise Stalled(
                    f"{len(self._parked)} step(s) wait for a slot, and nothing "
                    f"running holds one: {', '.join(d.key for d in self._parked)}")
        return n + self._collect(block=(n == 0))

    def _offer(self, d: Deferred) -> None:
        """Start `d` if its claim lets it start now, else keep it back."""
        if d.claim is None or d.claim():
            self._start(d)
        else:
            self._parked.append(d)

    def _unpark(self) -> None:
        """Offer every kept-back step again, oldest first."""
        parked, self._parked = self._parked, []
        for d in parked:
            self._offer(d)

    def _start(self, d: Deferred) -> None:
        if self._pool is None:
            from concurrent.futures import ThreadPoolExecutor
            self._pool = ThreadPoolExecutor(max_workers=self.jobs,
                                            thread_name_prefix="build-step")
        self._inflight[self._pool.submit(_guard, d)] = d

    def _collect(self, *, block: bool) -> int:
        """Apply the finished steps — waiting for one first if `block` — in key
        order among those that finished together. How many were applied."""
        if not self._inflight:
            return 0
        from concurrent.futures import FIRST_COMPLETED, wait
        if block:
            done, _ = wait(list(self._inflight), return_when=FIRST_COMPLETED)
        else:
            done = [f for f in self._inflight if f.done()]
        for f in sorted(done, key=lambda f: self._inflight[f].key):
            d = self._inflight.pop(f)
            d.apply(f.result())            # `_guard` made any escape a value
        # A step that finished has given back its slot (its worker releases it
        # before the work returns), so a step kept back for one may start now.
        if done:
            self._unpark()
        return len(done)

    def _stop_pool(self, *, wait: bool) -> None:
        pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=wait, cancel_futures=not wait)
        if not wait:
            self._inflight.clear()
            self._parked.clear()

    def quiesce(self) -> "Session":
        """Assert `Quiescent` and pump once more, so the stall rules can fire.

        Asserted unconditionally: on a healthy build every step is Done, nothing
        is Blocked, and the diagnosis rules match nothing. The harness states the
        observation; the rules decide what it means. A partner is told too, and
        what it concludes -- a failure, say -- reaches the build before it stops.
        """
        self.engine.assert_("Quiescent", id="quiescent")
        self.engine.pump()
        self.drain()
        if self.partner is not None:
            self.partner.step()
            if self.partner.quiesce():
                self.engine.pump()
                self.drain()
        return self

    # ---- what the rules said ----
    @property
    def logs(self) -> list[dict]:
        """Every `log` action the rules performed, as events.

        Sent only to stderr, they would be gone. Keeping them is what lets a
        reporter render model-level diagnostics — the stall message, the
        unplaceable message — from what the rules actually emitted, rather than
        from a Python `if` that re-derives the same conclusion in a second place.
        """
        return list(self._logs)

    def errors(self) -> list[str]:
        return [str(e.get("message", "")) for e in self._logs
                if str(e.get("level", "")).upper() == "ERROR"]
