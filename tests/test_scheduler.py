# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Scheduler behaviour, driven directly through pyds (rules/scheduler.ds).

These assert on the fact store as the real lifecycle runs under mock handlers.
"""
import pytest

LINEAR = """
rule compile:
    BuildRequested
->
    emit Step     logical id: "a.o" tool: "cc" argv: "cc -c a.c"
    emit Output   logical name: "a.o" step: "a.o" pathname: "a.o"
    emit Consumes logical step: "a.o" product: "a.c"
rule link:
    BuildRequested
->
    emit Step     logical id: "prog" tool: "cc" argv: "cc -o prog a.o"
    emit Output   logical name: "prog" step: "prog" pathname: "prog"
    emit Consumes logical step: "prog" product: "a.o"
"""

TWO_FRAGMENT = """
schema Asrc scope logical:
    obj: String key
    src: String key
rule a_src:
    BuildRequested
->
    emit Asrc logical obj: "a.o" src: "a.c"
rule a_compile:
    Asrc s
->
    emit Step     logical id: s.obj tool: "cc" argv: "cc -c {s.src}"
    emit Output   logical name: s.obj step: s.obj pathname: s.obj
    emit Consumes logical step: s.obj product: s.src
schema Bsrc scope logical:
    obj: String key
    src: String key
rule b_src:
    BuildRequested
->
    emit Bsrc logical obj: "b.o" src: "b.c"
rule b_compile:
    Bsrc s
->
    emit Step     logical id: s.obj tool: "cc" argv: "cc -c {s.src}"
    emit Output   logical name: s.obj step: s.obj pathname: s.obj
    emit Consumes logical step: s.obj product: s.src
rule link:
    BuildRequested
->
    emit Step     logical id: "prog" tool: "cc" argv: "cc -o prog a.o b.o"
    emit Output   logical name: "prog" step: "prog" pathname: "prog"
    emit Consumes logical step: "prog" product: "a.o"
    emit Consumes logical step: "prog" product: "b.o"
"""


def _wide(n):
    lines = [
        'rule gen:',
        '    BuildRequested',
        '->',
        '    emit Step   logical id: "s" tool: "cc" argv: "cc"',
        '    emit Output logical name: "s_out" step: "s" pathname: "s_out"',
    ]
    lines += [f'    emit Consumes logical step: "s" product: "p{i}"' for i in range(n)]
    return "\n".join(lines) + "\n"


def test_linear_build_completes(sched):
    s = sched(LINEAR).run("prog", leaves=["a.c", "cc"])
    assert s.done("a.o") and s.done("prog")
    assert s.product("a.o") and s.product("prog")
    assert s.build_ok("prog")


def test_step_blocked_until_inputs_are_products(sched):
    s = sched(LINEAR)
    s.eng.assert_("BuildRequested", root="prog")
    s.eng.pump()                                   # graph emitted; nothing hashed yet
    s.mark_needed()                                # the closure, as seed_needed asserts it
    assert s.blocked("a.o"), "a.o should block while a.c/cc aren't Products"
    assert not s.ready("a.o")
    s.eng.assert_("Product", name="a.c", pathname="a.c", digest="leaf")
    s.eng.assert_("Product", name="cc", pathname="cc", digest="leaf")
    s.eng.pump()
    assert not s.blocked("a.o") and s.ready("a.o"), "a.o should unblock once inputs exist"


def test_unneeded_step_never_becomes_ready(sched):
    """The demand-closure gate (NeededStep).

    Leaf hashing alone prunes a step only when one of its own inputs went
    un-hashed; a step whose inputs are all shared with the requested closure
    would escape it. Here every input of both steps is a Product, so leaf
    hashing prunes nothing; only `a.o` is in the closure, so only `a.o` may run.
    """
    s = sched(LINEAR)
    s.eng.assert_("BuildRequested", root="prog")
    s.eng.pump()
    for n in ("a.c", "cc", "a.o"):          # nothing is missing for either step
        s.eng.assert_("Product", name=n, pathname=n, digest="leaf")
    # ...but only a.o was requested. depth 1: `prog` would be the root's own
    # producer, and a.o sits one hop behind it.
    s.eng.assert_("NeededStep", step="a.o", needed_by="prog", depth=1)
    s.eng.pump()
    s.drive()

    # Assert on Dispatched/Done, not Ready: `ready` negates on Done, so Ready is
    # RETRACTED (TMS) the moment the step completes. Ready is transient evidence;
    # Dispatched and Done are the durable record of what actually ran.
    assert s.dispatched("a.o") and s.done("a.o"), "the needed step must still run"
    assert not s.dispatched("prog"), "prog ran though nothing asked for it"
    assert not s.done("prog"), "prog completed though it is outside the closure"
    assert not s.ready("prog"), "prog is outside the closure; it must never go Ready"


def test_two_fragments_plus_link(sched):
    """Two fragments compiled, then linked: a multi-step chain completes."""
    s = sched(TWO_FRAGMENT).run("prog", leaves=["a.c", "b.c", "cc"])
    assert s.done("a.o") and s.done("b.o") and s.done("prog")
    assert s.build_ok("prog")


@pytest.mark.parametrize("n", [4, 24, 34, 64, 128, 256])
def test_wide_fanin_unblocks(sched, n):
    """A step consuming N inputs is no longer Blocked once all N are
    Products."""
    leaves = [f"p{i}" for i in range(n)] + ["cc"]
    s = sched(_wide(n)).run("s_out", leaves=leaves)
    assert not s.blocked("s"), f"step stuck Blocked at fan-in N={n}"
    assert s.done("s") and s.product("s_out") and s.build_ok("s_out")


def test_cache_hit_reuses_without_dispatch(sched):
    """A StepKey that matches a Cached entry takes the reuse path: Product + Done,
    and exec.run is never dispatched."""
    s = sched(LINEAR, cached={"a.o": "k_a.o"}).run("prog", leaves=["a.c", "cc"])
    assert s.done("a.o") and s.product("a.o")
    assert not s.dispatched("a.o"), "a.o was a cache hit; it must not run"
    assert s.dispatched("prog"), "prog had no cache entry; it must run"
    assert s.build_ok("prog")


EXTERNAL = """
rule act:
    BuildRequested
->
    emit Step     logical id: "flash" tool: "sh" effect: "external" argv: "flash the board"
    emit Output   logical name: "flash.stamp" step: "flash" pathname: "flash.stamp"
    emit Consumes logical step: "flash" product: "fw.bin"
"""


def test_external_step_reuses_nothing(sched):
    """`effect: "external"`: a step that acts on the world is never answered
    from cache. Its result is not a function of its declared inputs (flashing
    a board, whose state is not in the step key).

    The harness enforces it: it asserts no Cached for an external step's
    outputs, so `reuse` has nothing to match and `run` fires. The cache is
    pre-seeded with a matching entry, which for a pure step would take the
    reuse path (test_cache_hit_reuses_without_dispatch), and the step
    dispatches anyway.
    """
    s = sched(EXTERNAL, cached={"flash.stamp": "k_flash"}).run(
        "flash.stamp", leaves=["fw.bin", "sh"])
    assert s.dispatched("flash"), "an external step must run even on a cache hit"
    assert s.done("flash")


# ── knob defaults: ParamDefault + Parameter -> Cfg ───────────────────────────
#
# These run against the engine through pyds with no harness at all, so a rule
# change is checked here, with a fixture, before any harness code touches it.

KNOBS = """
rule knobs:
    BuildRequested
->
    emit ParamDefault logical name: "cc" val: "gcc" prefix: "" suffix: ""
    emit ParamDefault logical name: "opt" val: "-O2" prefix: "" suffix: ""

rule compile:
    Cfg cc where cc.name == "cc"
    Cfg opt where opt.name == "opt"
->
    emit Step     logical id: "a.o" tool: "cc" argv: "{cc.val} {opt.val} -c -o a.o a.c"
    emit Output   logical name: "a.o" step: "a.o" pathname: "a.o"
    emit Consumes logical step: "a.o" product: "a.c"
"""


def _cfg(s):
    return {f.get("name"): f.get("val") for f in s.facts("Cfg")}


def test_cfg_falls_back_to_the_declared_default(sched):
    """With no -D, `Cfg` takes the buildfile's ParamDefault.

    `no Parameter p -> emit Parameter` is a rule feeding its own negated
    premise ([LCYC.8.1]). Three facts, ParamDefault (buildfile), Parameter
    (harness) and Cfg (scheduler), have three producers, so there is no cycle.
    """
    s = sched(KNOBS).run("a.o", leaves=["a.c", "cc"])
    assert _cfg(s) == {"cc": "gcc", "opt": "-O2"}
    assert s.done("a.o")


def test_cfg_prefers_an_explicit_parameter(sched):
    """A -D Parameter overrides the default, and only for the knob it names."""
    s = sched(KNOBS).run("a.o", leaves=["a.c", "cc"], params={"cc": "clang"})
    assert _cfg(s) == {"cc": "clang", "opt": "-O2"}


def test_cfg_reaches_the_argv_that_runs(sched):
    """The resolved value interpolates into the recipe, which a recipe rule
    reads.
    """
    s = sched(KNOBS).run("a.o", leaves=["a.c", "cc"], params={"opt": "-O0 -g"})
    argv = [f.get("argv") for f in s.facts("Step") if f.get("id") == "a.o"]
    assert argv == ["gcc -O0 -g -c -o a.o a.c"], argv


def test_parameter_without_a_declared_default_yields_no_cfg(sched):
    """A -D for a knob no buildfile declares resolves to nothing.

    `Cfg` is the resolution of a declared knob, so the buildfile is the one
    place a knob's existence is stated.
    """
    s = sched(KNOBS).run("a.o", leaves=["a.c", "cc"], params={"typo": "x"})
    assert "typo" not in _cfg(s)


# ── Graph seeds expansion, BuildRequested seeds demand ───────────────────────

GRAPH_SEEDED = """
rule compile:
    Graph
->
    emit Step     logical id: "a.o" tool: "cc" argv: "cc -c a.c"
    emit Output   logical name: "a.o" step: "a.o" pathname: "a.o"
    emit Consumes logical step: "a.o" product: "a.c"
"""


def test_graph_seeds_expansion(sched):
    """A buildfile keyed on `Graph` expands and builds.

    `Graph` describes the build; `BuildRequested` asks for a product. The graph
    expands without anything being demanded of it.
    """
    s = sched(GRAPH_SEEDED).run("a.o", leaves=["a.c", "cc"])
    assert s.done("a.o") and s.build_ok("a.o")


def test_graph_expands_before_anything_is_demanded(sched):
    """The graph exists after the Graph pump, with no BuildRequested yet.

    So the roots are a plain read over Output/Consumes.
    """
    s = sched(GRAPH_SEEDED)
    s.eng.assert_("Graph", id="graph")
    s.eng.pump()
    assert [f.get("id") for f in s.facts("Step")] == ["a.o"]
    assert not s.facts("BuildRequested"), "nothing should be demanded yet"
    assert not s.facts("Ready"), "nothing schedules before demand"


def test_buildrequested_seeded_buildfiles_still_work(sched):
    """A buildfile keyed on BuildRequested still works, unmigrated.

    The harness asserts both seeds, so this is the linear graph the rest of
    this file exercises.
    """
    s = sched(LINEAR).run("prog", leaves=["a.c", "cc"])
    assert s.done("a.o") and s.done("prog") and s.build_ok("prog")


# ── stall diagnosis is a join, not a print ───────────────────────────────────

STALLED = """
rule compile:
    BuildRequested
->
    emit Step     logical id: "a.o" tool: "cc" argv: "cc -c a.c"
    emit Output   logical name: "a.o" step: "a.o" pathname: "a.o"
    emit Consumes logical step: "a.o" product: "a.c"
    emit Consumes logical step: "a.o" product: "missing.h"
"""


def test_stall_names_the_missing_input(sched):
    """A build that cannot proceed fails, naming the input that stopped it.

    `missing.h` is consumed by a step and produced by nothing, so `a.o` stays
    Blocked. The harness asserts quiescence, and the diagnosis is a join that
    lands in the record.
    """
    s = sched(STALLED).run("a.o", leaves=["a.c", "cc"])
    assert not s.done("a.o")
    assert s.has("Stalled", "a.o"), "quiescence + Blocked should derive Stalled"
    assert s.build_failed("a.o"), "a stall must fail the build, not hang it"


def test_healthy_build_derives_no_stall(sched):
    """The negative: quiescence alone must not accuse a build that finished.

    `stalled` joins Blocked and negates Done, so a completed graph matches
    nothing, and emits no BuildFailed.
    """
    s = sched(LINEAR).run("prog", leaves=["a.c", "cc"])
    assert s.build_ok("prog")
    assert not s.facts("Stalled"), [f.get("step") for f in s.facts("Stalled")]
    assert not s.build_failed("prog")


# ── a positive join on a harness-asserted Placement ──────────────────────────
#
# The scheduler does not gate `compute_key` on Placement: cache.key resolves
# placement and asserts the result. These tests patch the gate in, adding
# `Placement pl where pl.step == r.step` to `compute_key`, and show the
# lifecycle still completes: a positive join on a harness-asserted fact does
# not leave a step Blocked, as `ready`'s join on `NeededStep` does not.
#
# Run call_driven: the default mock asserts a StepKey for any Ready step
# whether or not `compute_key` fired.

_SERVICE_ANCHOR = "service cache.key:\n"

_SERVICE_GATED = """service place.resolve:
    "Resolve a step's `require` to a concrete target; assert Placement{step, target} or Unplaceable{step, require}. Async."
    kwarg step: String
    no response

service cache.key:
"""

_KEY_RULE = """rule compute_key:
    "A Ready step's key is computed once."
    Ready r
    no StepKey k where k.step == r.step
->
    call cache.key step: r.step nocooldown
"""

_KEY_RULE_GATED = """rule place:
    Ready r
    no Placement pl where pl.step == r.step
->
    call place.resolve step: r.step nocooldown

rule compute_key:
    "A Ready step's key is computed once it is placed."
    Ready r
    Placement pl where pl.step == r.step
    no StepKey k where k.step == r.step
->
    call cache.key step: r.step nocooldown
"""

# Two edits: the effect has to be DECLARED as well as called. DS rejects
# `call place.resolve` against an undeclared service outright
# (DS_VALIDATE_UNKNOWN_SERVICE) — which is the effect-signature discipline
# already enforced by the compiler on the rules side. The handler-registry check
# asks for is the other half of the same invariant.
PLACEMENT_GATE = [(_SERVICE_ANCHOR, _SERVICE_GATED), (_KEY_RULE, _KEY_RULE_GATED)]


def test_baseline_lifecycle_is_call_driven(sched):
    """Control. The ungated lifecycle completes when driven purely by its calls.

    So a stall in the gated test below is the rule change's, not the
    call-driven mock's.
    """
    s = sched(LINEAR, call_driven=True).run("prog", leaves=["a.c", "cc"])
    diag = (f"dispatched={s.dispatch_order} pending={s.calls} "
            f"ready={[f.get('step') for f in s.facts('Ready')]} "
            f"blocked={[f.get('step') for f in s.facts('Blocked')]} "
            f"needed={[f.get('step') for f in s.facts('NeededStep')]} "
            f"keys={[f.get('step') for f in s.facts('StepKey')]} "
            f"products={s.product_names()}")
    assert s.done("a.o") and s.done("prog"), diag
    assert s.build_ok("prog"), diag


def test_placement_gate_does_not_stall(sched):
    """Gating `compute_key` on a harness-asserted `Placement` completes.

    `ready -> place -> compute_key -> reuse | run` completes, every step is
    placed, and the build reaches BuildOk.
    """
    s = sched(LINEAR, call_driven=True, patch=PLACEMENT_GATE).run(
        "prog", leaves=["a.c", "cc"])
    placed = {f.get("step") for f in s.facts("Placement")}
    assert placed == {"a.o", "prog"}, placed
    assert s.done("a.o") and s.done("prog")
    assert s.build_ok("prog"), "gating compute_key on Placement stalled the build"


@pytest.mark.parametrize("n", [4, 64, 256])
def test_placement_gate_survives_wide_fanin(sched, n):
    """The gate under a wide fan-in, which is where a join problem would show.

    A stuck-`Blocked` from a positive join would not necessarily appear on a
    two-step graph; the fan-in is the case that would break.
    """
    leaves = [f"p{i}" for i in range(n)] + ["cc"]
    s = sched(_wide(n), call_driven=True, patch=PLACEMENT_GATE).run("s_out", leaves=leaves)
    assert not s.blocked("s"), f"placement gate stuck Blocked at fan-in N={n}"
    assert s.done("s") and s.build_ok("s_out")


UNPLACEABLE = """
rule act:
    BuildRequested
->
    emit Step     logical id: "arm-only" tool: "cc" require: "arm64 wheel" argv: "cc -o x x.c"
    emit Output   logical name: "x" step: "arm-only" pathname: "x"
    emit Consumes logical step: "arm-only" product: "x.c"
"""


def test_unplaceable_fails_the_build(sched):
    """A step no target's capabilities cover is a failure, not a wait.

    The harness asserts `Unplaceable`; the rule turns it into `BuildFailed`
    with a message naming the require set that could not be met.
    """
    s = sched(UNPLACEABLE)
    s.eng.assert_("BuildRequested", root="x")
    s.eng.pump()
    s.eng.assert_("Unplaceable", step="arm-only", require="arm64 wheel")
    s.eng.pump()
    assert s.build_failed("x")
    assert not s.build_ok("x")


NO_INPUTS = """
rule render:
    BuildRequested
->
    emit Step   logical id: "render" tool: "sh" argv: "render the book"
    emit Output logical name: "book.html" step: "render" pathname: "book.html"
"""


def test_input_less_step_reuses_nothing(sched):
    """Default-deny: a step that declares no Consumes is never answered from
    cache. It keys on argv + tool + target + toolchain and nothing else, so no
    edit to anything it reads could invalidate it.

    The harness enforces it: it declines the entry, so `reuse` has nothing to
    match and `run` fires. The cache is pre-seeded with a matching entry, which
    for a step with inputs takes the reuse path
    (test_cache_hit_reuses_without_dispatch); this one dispatches anyway.
    """
    s = sched(NO_INPUTS, cached={"book.html": "k_render"}).run(
        "book.html", leaves=["sh"])
    assert s.dispatched("render"), "an input-less step must run even on a cache hit"
    assert s.done("render")


def test_failure_halts_dependents(sched):
    s = sched(LINEAR, fail={"a.o"}).run("prog", leaves=["a.c", "cc"])
    assert s.failed("a.o")
    assert s.build_failed("prog")
    assert not s.done("prog") and not s.product("prog"), "link must not run after a.o failed"


def test_unsatisfiable_input_fails_build(sched):
    """An Unsatisfiable input (harness-asserted) drives BuildFailed, not a hang."""
    s = sched(LINEAR)
    s.eng.assert_("BuildRequested", root="prog")
    s.eng.pump()
    s.mark_unsatisfiable("a.c")
    assert s.build_failed("prog")


# ── conditional knobs: prefix/suffix wrap a SUPPLIED value ───────────────────

WRAPPED = """
rule knobs:
    BuildRequested
->
    emit ParamDefault logical name: "alloc_mode" val: "" prefix: "-DDS_ALLOC_MODE=" suffix: ""
    emit ParamDefault logical name: "version" val: "" prefix: "-DV=\\"" suffix: "\\""

rule compile:
    Cfg am where am.name == "alloc_mode"
    Cfg vr where vr.name == "version"
->
    emit Step     logical id: "a.o" tool: "cc" argv: "cc {am.val} {vr.val} -c a.c"
    emit Output   logical name: "a.o" step: "a.o" pathname: "a.o"
    emit Consumes logical step: "a.o" product: "a.c"
"""


def test_an_unset_conditional_knob_contributes_nothing(sched):
    """An unset flag knob vanishes entirely, not rendering as an empty
    `-DDS_ALLOC_MODE=`. prefix/suffix apply to a supplied value only; the
    fallback is used verbatim."""
    s = sched(WRAPPED).run("a.o", leaves=["a.c", "cc"])
    assert _cfg(s) == {"alloc_mode": "", "version": ""}


def test_a_supplied_conditional_knob_is_wrapped(sched):
    """…and when -D supplies one, the whole token appears."""
    s = sched(WRAPPED).run("a.o", leaves=["a.c", "cc"],
                           params={"alloc_mode": "arena", "version": "0.9.2"})
    assert _cfg(s) == {"alloc_mode": "-DDS_ALLOC_MODE=arena",
                       "version": '-DV="0.9.2"'}


def test_the_wrapped_value_reaches_the_argv(sched):
    """Both knobs at once, in the recipe — an unset one leaves no stray spacing
    artefact that a later flag could be glued to."""
    s = sched(WRAPPED).run("a.o", leaves=["a.c", "cc"], params={"alloc_mode": "arena"})
    argv = [f.get("argv") for f in s.facts("Step") if f.get("id") == "a.o"]
    assert argv == ["cc -DDS_ALLOC_MODE=arena  -c a.c"], argv


def test_a_pass_through_knob_states_empty_wrappers(sched):
    """"" + value + "" is the value, which is why one rule pair serves both knob
    shapes instead of two.

    The wrappers are stated: an emit that gives no value to a non-nullable
    slot does not compile ([LGRA.13.11]).
    """
    s = sched(KNOBS).run("a.o", leaves=["a.c", "cc"], params={"cc": "clang"})
    assert _cfg(s)["cc"] == "clang"


# An OMITTED affix is not a case: an emit that gives no value to a
# non-nullable slot does not compile ([LGRA.13.11]), so the stated `prefix: ""
# suffix: ""` above is the only form there is, and the test above is its pin.
