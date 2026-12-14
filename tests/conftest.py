# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Shared fixtures for the build-unit test suite.

Two layers (see test_scheduler.py / test_v2_cli.py):

  • scheduler tests drive rules/scheduler.ds directly through pyds, with a mock
    handler layer that replicates build-unit's drain loop (answer cache.key with
    a StepKey, answer exec.run with Dispatched + StepResult + StepOutput), so the
    scheduler's rules run through their lifecycle and assertions are made on the
    fact store.

  • CLI tests run `build_unit.cli.main` in-process for what needs the whole
    harness (real cc, the on-disk cache, the record, replay).
"""
import shutil
import subprocess
from pathlib import Path

import pytest

BUILD_DIR = Path(__file__).resolve().parent.parent          # the repository root

# Asked of the package, not rebuilt from the layout: these are package data,
# so where they live is `cli.py`'s to say, and the tests run as well against an
# installed build_unit as against this checkout.
from build_unit.cli import DIALECT_FILE as DIALECT     # noqa: E402
from build_unit.cli import RULES_DIR                   # noqa: E402
from build_unit.cache import STORE_ENV                 # noqa: E402
from build_unit.effects import STEP_TIMEOUT_ENV        # noqa: E402
from build_unit.placement import INI_ENV               # noqa: E402
from build_unit.remote import RUN_ID_ENV               # noqa: E402

# What a build reads from its environment. The suite runs as a step of a
# build (release.build's `suite`), whose own `--run-id` is in that
# environment, so each test starts with none of them and sets what it means.
BUILD_ENV = (RUN_ID_ENV, INI_ENV, STEP_TIMEOUT_ENV, STORE_ENV)


@pytest.fixture(autouse=True)
def _no_ambient_build_env(monkeypatch):
    for name in BUILD_ENV:
        monkeypatch.delenv(name, raising=False)

SCHED = RULES_DIR / "scheduler.ds"

# vocabulary every test buildfile opens with
PRELUDE = (
    "import scheduler\n"
    "from scheduler import Step, Output, Consumes, Product, BuildRequested\n"
    "from scheduler import Parameter, ParamDefault, Cfg, Graph\n"
    "from scheduler import Stamp, Report, CaseFailed\n"
    "from scheduler import Env, Capture, Materialized, Isolated, Workdir\n"
    # Verify and Unverified only, not Verified, as loader.py's IMPORT_HEADER:
    # test buildfiles get the vocabulary real buildfiles have.
    "from scheduler import Verify, Unverified\n"
)


def _compile(text, tmp_path, patch=None):
    """Compile a buildfile to a .dsc with dsc, the way build-unit does. Returns the bytes.

    `patch` is an (old, new) pair applied to the shipped scheduler source before
    compiling, to run a rule-shape change against the real lifecycle. A patch
    fails when the rule it edits is reworded.
    """
    sched_src = SCHED.read_text()
    for old, new in (patch or ()):
        assert old in sched_src, (
            "scheduler patch no longer applies — the text it targets was reworded.\n"
            f"looked for:\n{old}")
        sched_src = sched_src.replace(old, new, 1)
    # The libraries alone in their own directory: `dsc` reads every `.ds` under
    # `-L`, so nothing else may be there.
    libs = tmp_path / "libs"
    libs.mkdir(exist_ok=True)
    (libs / "scheduler.ds").write_text(sched_src)
    # The scheduler imports what it shares with a partner engine: part of it.
    shutil.copy(RULES_DIR / "partner.ds", libs / "partner.ds")
    # A program names its dialect on its `use` line; the file goes by `-d`.
    from build_unit.loader import dsc_path
    r = subprocess.run(
        [dsc_path(), "compile", "-", "-o", "-", "--filename", "bu.ds",
         "-d", str(DIALECT), "-L", "."],
        input=("use build_unit\n" + PRELUDE + text).encode(),
        capture_output=True, cwd=libs)
    assert r.returncode == 0, f"dsc compile failed:\n{r.stderr.decode()}"
    return r.stdout


class Scheduler:
    """A pyds engine loaded with a compiled buildfile, plus mock handlers.

    The real services (cache.key / exec.run) are dropped at the callback, since
    working memory is not mutated mid-pump; `run()` inspects the working memory
    between pumps and asserts the facts build-unit's handlers would: StepKey
    for a Ready step, then Dispatched + StepResult + a StepOutput per Output for
    a step the `run` rule would dispatch. The scheduler advances through its
    lifecycle with no toolchain, and every decision stays the rules'.
    """

    def __init__(self, dsc, fail=(), cached=(), call_driven=False):
        import pyds
        from build_unit.names import wrap
        # Asserted into and read by the names the harness spells, as the
        # harness's own Session does: the buildfile imports the scheduler, so its
        # schemas are `scheduler.*` ([LIMP.13], build_unit/names.py).
        self.eng = wrap(pyds.Engine())
        self.eng.load_dsc(dsc)
        # Default: drop calls and emulate the effects by inspecting WM between
        # pumps. That bypasses the rules that issue the calls: `drive` asserts a
        # StepKey for any Ready step whether or not `key` fired. It tests the
        # lifecycle's reactions, not a call rule's premises.
        #
        # call_driven=True captures the calls instead and services only what the
        # rules actually asked for, the way the real drain loop does. Use it when
        # the thing under test is whether a rule fires at all.
        self.calls = []
        self.call_driven = call_driven
        self.eng.set_call_callback(self.calls.append if call_driven else (lambda *a: None))
        self.live = {}
        self.eng.on_event = self._stream
        self.fail = set(fail)                            # step ids whose exec.run "fails"
        self.cached = dict(cached)                       # output name -> cache key to pre-seed
        self._dispatched = set()
        self.dispatch_order = []                         # step ids in the order they were run

    # ---- working-memory mirror (built from the fact stream) ----
    def _stream(self, ev):
        from pyds import events
        match ev:
            case events.FactAssert() | events.FactModify():
                try:
                    f = self.eng.facts[ev.fact_id]
                except KeyError:
                    return None
                self.live[int(ev.fact_id)] = (f.schema, dict(f.slots))
            case events.FactRetract():
                self.live.pop(int(ev.fact_id), None)
        return None

    def facts(self, schema):
        own = self.eng.own(schema)
        return [sl for s, sl in list(self.live.values()) if s == own]

    def has(self, schema, step):
        return any(sl.get("step") == step for sl in self.facts(schema))

    def product_names(self):
        return sorted(sl.get("name") for sl in self.facts("Product"))

    def _outputs_of(self, step):
        return [sl for sl in self.facts("Output") if sl.get("step") == step]

    def _key(self, step):
        return "k_" + step

    # convenience predicates used by tests
    def blocked(self, s):  return self.has("Blocked", s)
    def ready(self, s):    return self.has("Ready", s)
    def done(self, s):     return self.has("Done", s)
    def failed(self, s):   return self.has("Failed", s)
    def dispatched(self, s): return self.has("Dispatched", s)
    def product(self, n):  return n in self.product_names()
    def build_ok(self, r): return any(sl.get("root") == r for sl in self.facts("BuildOk"))
    def build_failed(self, r): return any(sl.get("root") == r for sl in self.facts("BuildFailed"))

    # ---- lifecycle control ----
    def mark_needed(self):
        """Assert NeededStep for every Step, as the harness does for the demand
        closure: `ready` joins it, so nothing becomes Ready without it.

        The harness asserts it for the closure it walked; these tests build
        their whole graph, so the closure is every Step. Runs after the pump
        that expands the graph, when the Step facts appear.

        There is no walk here, so `needed_by`/`depth` carry the root-step
        values. Nothing in these tests reads them."""
        for sl in self.facts("Step"):
            self.eng.assert_("NeededStep", step=sl.get("id"),
                             needed_by="", depth=0)
        self.eng.pump()
        return self

    def hydrate_cached(self):
        """Assert the pre-seeded Cached entries, as the harness's cache lookup
        does, except for outputs whose producing step is `effect: "external"`
        or declares no Consumes.

        The harness declines both, so `reuse` has nothing to match and `run`
        fires: an external step acts on the world, and a step with no declared
        inputs has a key no edit could invalidate. Runs after the graph pump,
        which asserts the Step/Output/Consumes facts it reads."""
        external = {sl.get("id") for sl in self.facts("Step")
                    if sl.get("effect") == "external"}
        declares = {sl.get("step") for sl in self.facts("Consumes")}
        producer = {sl.get("name"): sl.get("step") for sl in self.facts("Output")}
        for name, key in self.cached.items():
            if producer.get(name) in external or producer.get(name) not in declares:
                continue
            self.eng.assert_("Cached", name=name, step_key=key, pathname=name, digest="cached")
        return self

    def request(self, root, leaves=(), params=None):
        """Seed the build: -D Parameters, BuildRequested, the leaf inputs as
        Products, then pump.

        Parameters go in BEFORE BuildRequested, as the real harness does
        asserts them ahead of the seed) — the `cfg_from_param` /
        `cfg_from_default` pair resolves on the same pump that expands the graph,
        so a recipe rule reading `Cfg` sees the answer immediately."""
        for name, value in (params or {}).items():
            self.eng.assert_("Parameter", name=name, val=value)
        # Graph seeds expansion, BuildRequested seeds demand, in two separate
        # pumps: the graph exists before anything is asked of it. Both are
        # asserted, as the harness asserts both, so a buildfile keyed on
        # BuildRequested expands on the second pump.
        self.eng.assert_("Graph", id="graph")
        self.eng.pump()
        self.eng.assert_("BuildRequested", root=root)
        for n in leaves:
            self.eng.assert_("Product", name=n, pathname=n, digest="leaf")
        self.eng.pump()                                  # the graph exists from here
        self.hydrate_cached()                            # as the harness does, post-graph
        return self.mark_needed()

    def _service_calls(self):
        """Service exactly the effects the rules asked for (call_driven mode).

        Mirrors the real drain loop: take what was captured during the pump, handle
        it, assert the result, clear the queue. A step the rules never called for
        gets nothing, so a test shows whether a rule fires.
        """
        # Drain IN PLACE. `set_call_callback(self.calls.append)` binds the bound
        # method of the list that existed at construction, so rebinding
        # self.calls to a fresh list orphans the callback: every later call lands
        # in a list nothing reads, the queue looks permanently empty, and the loop
        # exits after one round having built nothing.
        pending, self.calls[:] = self.calls[:], []
        for req in pending:
            svc = req.get("service")
            step = (req.get("args") or {}).get("step", "")
            if svc == "place.resolve":
                self.eng.assert_("Placement", step=step, target="")
            elif svc == "cache.key":
                self.eng.assert_("StepKey", step=step, step_key=self._key(step))
            elif svc == "exec.run":
                self._dispatch(step)
        return bool(pending)

    def _dispatch(self, st):
        if st in self._dispatched:
            return
        self._dispatched.add(st)
        self.dispatch_order.append(st)
        self.eng.assert_("Dispatched", step=st)
        code = 1 if st in self.fail else 0
        self.eng.assert_("StepResult", step=st, exit=code)
        if code == 0:
            for o in self._outputs_of(st):
                self.eng.assert_("StepOutput", name=o.get("name"), step=st,
                                 pathname=o.get("pathname"), digest="out_" + o.get("name"))

    def drive(self, max_rounds=500):
        """Run build-unit's drain loop with the mock handlers until quiescent."""
        for _ in range(max_rounds):
            if self.call_driven:
                if not self._service_calls():
                    return self.quiesce()
                self.eng.pump()
                continue
            changed = False
            # cache.key: a Ready step with no StepKey gets one
            for sl in self.facts("Ready"):
                st = sl.get("step")
                if not self.has("StepKey", st):
                    self.eng.assert_("StepKey", step=st, step_key=self._key(st))
                    changed = True
            # exec.run: a keyed step with no matching Cached and not yet Dispatched runs
            cached_keys = {c.get("step_key") for c in self.facts("Cached")}
            for sl in self.facts("StepKey"):
                st, key = sl.get("step"), sl.get("step_key")
                if st in self._dispatched or key in cached_keys:
                    continue                              # already run, or a cache hit (reuse fires)
                self._dispatched.add(st)
                self.dispatch_order.append(st)
                self.eng.assert_("Dispatched", step=st)
                code = 1 if st in self.fail else 0
                self.eng.assert_("StepResult", step=st, exit=code)
                if code == 0:
                    for o in self._outputs_of(st):
                        self.eng.assert_("StepOutput", name=o.get("name"), step=st,
                                         pathname=o.get("pathname"), digest="out_" + o.get("name"))
                changed = True
            if not changed:
                break
            self.eng.pump()
        return self.quiesce()

    def quiesce(self):
        """Assert Quiescent, as the drain loop does when nothing is in flight.

        Only the loop can observe this, so the harness states it and the `stalled`
        / `stalled_on_input` rules do the diagnosis. Asserted unconditionally at the
        end of a drive: on a healthy build every step is Done, so `stalled` cannot
        match and nothing is emitted.
        """
        self.eng.assert_("Quiescent", id="quiescent")
        self.eng.pump()
        return self

    def run(self, root, leaves=(), params=None, **kw):
        """request + drive in one call (the common case)."""
        return self.request(root, leaves=leaves, params=params).drive(**kw)

    def mark_unsatisfiable(self, name):
        self.eng.assert_("Unsatisfiable", name=name)
        self.eng.pump()
        return self


@pytest.fixture
def sched(tmp_path):
    """Factory: sched(buildfile_text, fail=…, cached=…, patch=…) -> a Scheduler."""
    def _make(text, patch=None, **kw):
        return Scheduler(_compile(text, tmp_path, patch=patch), **kw)
    return _make


@pytest.fixture(scope="session")
def bu_dir():
    return BUILD_DIR


# The CLI is exercised in-process (`from build_unit.cli import main`, as
# tests/test_v2_cli.py does), so no fixture skips for want of a binary.
