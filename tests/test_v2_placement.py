# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Placement resolution — where a step belongs.

Resolution only; running a step on another host is test_v2_remote's. These
pin that the harness knows where a step belongs.
"""
import hashlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit import placement                                  # noqa: E402

CAPS = {
    "localhost": frozenset("amd64 linux gcc14.2 docker".split()),
    "host-arm64-linux": frozenset("arm64 linux docker microctl".split()),
    "host-arm64-darwin": frozenset("arm64 darwin clang21.0 wheel".split()),
}


def test_an_empty_require_is_local_without_any_config():
    """An empty `require` is local, with or without a fleet config."""
    assert placement.resolve("s", "", {}) == placement.LOCAL
    assert placement.is_local(placement.resolve("s", "", CAPS))


def test_a_require_this_host_cannot_meet_does_not_resolve_here():
    """`arm64 darwin clang21.0` resolves to the target that advertises it,
    never to localhost."""
    target = placement.resolve("release-darwin", "arm64 darwin clang21.0", CAPS)
    assert target == "host-arm64-darwin"
    assert not placement.is_local(target)


def test_capabilities_cover_rather_than_equal():
    """A host that can do more is not disqualified: a target carrying
    `microctl` and `docker` on top of `arm64 linux` takes a step wanting
    `arm64 linux`."""
    assert placement.resolve("s", "arm64 linux", CAPS) == "host-arm64-linux"


def test_nothing_covering_it_is_unplaceable():
    """None, not a fallback to local: a step nobody can run is a build
    failure, which the rules make it."""
    assert placement.resolve("s", "riscv64 vxworks", CAPS) is None


def test_placement_is_stable_and_uses_a_stable_digest():
    """Deterministic across runs, so a step's remote cache entry is found
    again.

    Two assertions: `hash()` is stable within a process and salted between
    them, so a same-process equality check alone would pass it. The second
    pins the algorithm, sha256, by recomputing it.
    """
    both = {"a": frozenset(["wheel"]), "b": frozenset(["wheel"])}
    got = placement.resolve("pyds-wheel", "wheel", both)
    assert got == placement.resolve("pyds-wheel", "wheel", both)

    digest = hashlib.sha256(b"pyds-wheel").hexdigest()[:8]
    assert got == sorted(both)[int(digest, 16) % len(both)]


def test_an_image_qualified_target_is_not_local(tmp_path):
    """`localhost|ds-build:latest` is this machine, not this environment."""
    assert not placement.is_local("localhost|ds-build:latest")


def test_caps_come_out_of_the_ini(tmp_path, monkeypatch):
    (tmp_path / "build.ini").write_text(
        "[caps]\nlocalhost = amd64 linux\nhost-arm64-darwin = arm64 darwin\n")
    monkeypatch.delenv(placement.INI_ENV, raising=False)
    # chdir, because the search order is $BUILD_INI -> ./build.ini -> <root>/build.ini
    # and pytest runs from the repo root, which may hold a real fleet config.
    # The test reads its own config, not the deployment's.
    monkeypatch.chdir(tmp_path)
    caps = placement.load_caps(tmp_path)
    assert caps["host-arm64-darwin"] == frozenset(["arm64", "darwin"])


def test_an_image_target_keeps_its_tag(tmp_path, monkeypatch):
    """A container row names its image with a tag, `alias|image:tag`. The `:`
    is part of the target, not a delimiter: configparser's default `=`-or-`:`
    would cut the target at the tag and make the tag a capability token."""
    (tmp_path / "build.ini").write_text(
        "[caps]\n"
        "host-amd64-linux|ds-musl:amd64-0123456789ab = amd64 linux musl\n"
        "host-amd64-linux = amd64 linux\n")
    monkeypatch.delenv(placement.INI_ENV, raising=False)
    monkeypatch.chdir(tmp_path)      # see above: the repo root has a real one
    caps = placement.load_caps(tmp_path)
    assert caps == {
        "host-amd64-linux|ds-musl:amd64-0123456789ab": frozenset(["amd64", "linux", "musl"]),
        "host-amd64-linux": frozenset(["amd64", "linux"]),
    }


def test_a_missing_ini_is_no_capabilities_not_all_of_them(tmp_path, monkeypatch):
    """An empty map means "nothing is available", so a step that requires
    something fails to resolve."""
    monkeypatch.delenv(placement.INI_ENV, raising=False)
    monkeypatch.chdir(tmp_path)      # see above: the repo root has a real one
    assert placement.load_caps(tmp_path) == {}
    assert placement.resolve("s", "arm64 darwin", {}) is None


# ── why the losers lost, recorded ─────────────────────────────────

def test_shortfall_names_the_token_a_target_lacked():
    """Per target, the tokens it lacks. A [caps] token is a string nobody
    verifies, so a wrong placement is read by the token a target failed on.
    """
    caps = {
        "host-arm64-darwin": frozenset({"arm64", "darwin", "clang21.0"}),
        "arm64-host": frozenset({"arm64", "linux", "gcc14.2"}),
        "host-amd64-linux": frozenset({"amd64", "linux"}),
    }
    short = placement.shortfall("arm64 darwin", caps)
    # The winner is absent: its shortfall is empty.
    assert "host-arm64-darwin" not in short, short
    assert short["arm64-host"] == frozenset({"darwin"}), short
    assert short["host-amd64-linux"] == frozenset({"arm64", "darwin"}), short


def test_a_local_step_has_no_shortfall():
    """An empty `require` is local, and has no shortfall against any
    target."""
    assert placement.shortfall("", {"a": frozenset({"x"})}) == {}


def test_shortfall_is_reported_even_when_placement_succeeds():
    """A step that placed records why the other candidates were not
    chosen.
    """
    caps = {"win": frozenset({"a", "b"}), "lose": frozenset({"a"})}
    assert placement.resolve("s", "a b", caps) == "win"
    assert placement.shortfall("a b", caps) == {"lose": frozenset({"b"})}


# ── eligibility is DERIVED, not computed in Python ────────────────

def _sess(tmp_path):
    """A session on the shipped scheduler ruleset, which holds the rules
    under test."""
    import pyds
    from build_unit.cli import DIALECT_FILE, RULES_DIR
    from build_unit.session import Session
    from build_unit.effects import builtin_registry
    # With the rules directory on the search path: the scheduler imports
    # what it shares with a partner engine (partner.ds). Compiled as a program,
    # so it names its dialect, which is the harness's.
    eng = pyds.Engine()
    eng.load_dsc(pyds.compile("use build_unit\n" + (RULES_DIR / "scheduler.ds").read_text(),
                              file="scheduler.ds", search_path=[RULES_DIR],
                              dialect_files=[DIALECT_FILE]))
    return Session(eng, builtin_registry(root=tmp_path)).attach()


def test_eligibility_is_derived_by_rule(tmp_path):
    """`require` and [caps] become facts and eligibility becomes a JOIN.

    "Does this target cover every token" is not a join, so it is asked as the
    negation of an existential: one Unmet per missing token, then `no Unmet`,
    block_input's shape.
    """
    s = _sess(tmp_path)
    try:
        s.engine.assert_("Step", id="s", tool="cc", argv="cc",
                         require="arm64 darwin", effect="")
        s.engine.assert_("Target", name="host-arm64-darwin")
        for tok in ("arm64", "darwin", "clang21.0"):
            s.engine.assert_("Cap", target="host-arm64-darwin", token=tok)
        s.engine.assert_("Target", name="arm64-host")
        for tok in ("arm64", "linux"):
            s.engine.assert_("Cap", target="arm64-host", token=tok)
        for tok in ("arm64", "darwin"):
            s.engine.assert_("Requires", step="s", token=tok)
        s.engine.pump()

        eligible = {e.slots.get("target", "")
                    for e in s.tape["Eligible"].where(step="s")}
        assert eligible == {"host-arm64-darwin"}, eligible

        # And why, per token, for the one that lost: "arm64-host does not
        # advertise darwin".
        unmet = {(u.slots.get("target", ""), u.slots.get("token", ""))
                 for u in s.tape["Unmet"].where(step="s")}
        assert unmet == {("arm64-host", "darwin")}, unmet
    finally:
        s.close()


def test_a_step_requiring_nothing_derives_no_eligibility(tmp_path):
    """An empty `require` emits no Requires facts, so there is nothing to
    join."""
    s = _sess(tmp_path)
    try:
        s.engine.assert_("Step", id="s", tool="cc", argv="cc", require="",
                         effect="")
        s.engine.assert_("Target", name="host-arm64-darwin")
        s.engine.assert_("Cap", target="host-arm64-darwin", token="arm64")
        s.engine.pump()
        assert list(s.tape["Eligible"]) == []
        assert list(s.tape["Unmet"]) == []
    finally:
        s.close()


def test_the_derived_choice_matches_the_python_resolver():
    """`resolve` and the handler agree on where a step goes. `resolve`
    answers the whole question for callers holding a caps dict; the handler
    joins Eligible and applies `index`, the same index function.
    """
    caps = {"a": frozenset({"x"}), "b": frozenset({"x"}), "c": frozenset({"y"})}
    eligible = sorted(t for t, have in caps.items() if {"x"} <= have)
    for step in ("one", "two", "three", "libds-darwin-arm64"):
        assert (placement.resolve(step, "x", caps)
                == eligible[placement.index(step, len(eligible))])


# ── the key knows where a step may run ──────────────────────────────────────

def _keyed(tmp_path, require, targets):
    """A step with one input and one output, under the given caps rows, and
    its key. `targets` maps a target name to its tokens."""
    from build_unit.effects import step_key
    s = _sess(tmp_path)
    s.engine.assert_("Product", name="a.c", pathname="a.c", digest="d-a")
    s.engine.assert_("Step", id="s", tool="", argv="cc -c a.c", require=require,
                     effect="")
    s.engine.assert_("Output", name="a.o", step="s", pathname="a.o")
    s.engine.assert_("Consumes", step="s", product="a.c")
    for name, tokens in targets.items():
        s.engine.assert_("Target", name=name)
        for tok in tokens:
            s.engine.assert_("Cap", target=name, token=tok)
    for tok in sorted(set(require.split())):
        s.engine.assert_("Requires", step="s", token=tok)
    s.engine.pump()
    try:
        return step_key(s, "s")
    finally:
        s.close()


def _part(key, kind):
    return dict(key.parts)[kind]


EMPTY = hashlib.sha256(b"").hexdigest()


def test_a_local_step_folds_no_placement(tmp_path, monkeypatch):
    """An empty `require` omits the section; the account still records it,
    as the digest of nothing."""
    monkeypatch.delenv("DS_IMAGE", raising=False)
    k = _keyed(tmp_path / "a", "", {"arm64-host|ds-build:latest": ("arm64", "linux")})
    assert _part(k, "place") == EMPTY


def test_the_same_environment_on_two_hosts_keys_alike(tmp_path, monkeypatch):
    """Two hosts satisfying the same caps with the same image are
    interchangeable, and placement is decided at dispatch, so the alias is not
    in the key."""
    monkeypatch.delenv("DS_IMAGE", raising=False)
    tokens = ("arm64", "linux", "gcc14.2")
    one = _keyed(tmp_path / "a", "arm64 linux gcc14.2",
                 {"arm64-host|ds-build:latest": tokens})
    two = _keyed(tmp_path / "b", "arm64 linux gcc14.2",
                 {"arm64-host|ds-build:latest": tokens,
                  "orchid|ds-build:latest": tokens})
    assert one.digest == two.digest


def test_a_different_image_is_a_different_key(tmp_path, monkeypatch):
    """The key's toolchain and image sections describe the coordinator, so
    the `place` section keeps the same argv in two images on two keys."""
    monkeypatch.delenv("DS_IMAGE", raising=False)
    tokens = ("amd64", "linux")
    build = _keyed(tmp_path / "a", "amd64 linux", {"host-amd64-linux|ds-build:latest": tokens})
    musl = _keyed(tmp_path / "b", "amd64 linux", {"host-amd64-linux|ds-musl:latest": tokens})
    assert build.digest != musl.digest


def test_a_different_require_is_a_different_key(tmp_path, monkeypatch):
    """Same argv, same inputs, different architecture asked for: two builds."""
    monkeypatch.delenv("DS_IMAGE", raising=False)
    caps = {"arm64-host|ds-build:latest": ("arm64", "linux"),
            "host-amd64-linux|ds-build:latest": ("amd64", "linux")}
    arm = _keyed(tmp_path / "a", "arm64 linux", caps)
    amd = _keyed(tmp_path / "b", "amd64 linux", caps)
    assert arm.digest != amd.digest
    assert _part(arm, "place") != EMPTY


def test_a_dry_run_folds_the_require_alone(tmp_path, monkeypatch):
    """A dry run asserts no caps, so nothing is Eligible and the section is the
    require tokens alone — deterministic, and it does not pretend to know the
    image."""
    monkeypatch.delenv("DS_IMAGE", raising=False)
    from build_unit.effects import place_items
    s = _sess(tmp_path)
    try:
        s.engine.assert_("Step", id="s", tool="", argv="cc", require="linux arm64",
                         effect="")
        s.engine.pump()
        assert place_items(s.tape, "s") == ["req=arm64 linux"]
    finally:
        s.close()
