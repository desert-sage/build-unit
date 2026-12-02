# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Verification: the vocabulary, the `sig` key section, and the negative.

The scheduler verifies nothing itself. A graph demands verification
(`Verify`), a step records either verdict (`Verified` / `Unverified`), and the
demand is in the step key, so a cache entry does not outlive a keyring
rotation.

The two rules are inert in a graph that emits no `Verify`, so both are driven
here to their failing outcome:

  * `verify_failed`: a demanded verification that comes back negative fails
    the build.
  * `block_unverified`: a demanded verification that returns nothing leaves
    its consumers Blocked.

The key section is checked by folding the composition by hand, as
test_v2_p6.py pins the key, both empty and filled.
"""
import sys
from pathlib import Path

import pytest

pyds = pytest.importorskip("pyds")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit import Session                                    # noqa: E402
from build_unit.effects import (builtin_registry, sig_pairs,      # noqa: E402
                                step_key)

# A miniature of rules/scheduler.ds carrying only what a key needs, plus the
# three verification schemas, as test_v2_p6.py's SRC is. A step with no
# `Verify` keys as if the section did not exist.
SRC = """use default

service cache.key:
    "Key a step."
    kwarg step: String
    no response

schema Product scope logical:
    name:     String key
    pathname: String mutable
    digest:   String mutable

schema Step scope logical:
    id:   String key
    tool: String mutable
    argv: String mutable

schema Output scope logical:
    name:     String key
    step:     String mutable
    pathname: String mutable

schema Consumes scope logical:
    step:    String key
    product: String key

schema Verify scope logical:
    product: String key
    keyring: String mutable
    method:  String mutable

schema Verified scope logical:
    product:  String key
    method:   String mutable
    keyring:  String mutable
    identity: String mutable

schema Unverified scope logical:
    product: String key
    reason:  String mutable
"""


@pytest.fixture
def s(tmp_path):
    eng = pyds.from_source(SRC)
    sess = Session(eng, builtin_registry(root=tmp_path)).attach()
    sess.engine.assert_("Product", name="a.c", pathname="src/a.c", digest="d-a")
    sess.engine.assert_("Product", name="cc", pathname="cc", digest="d-cc")
    yield sess
    sess.close()


def _step(s, consumes=("a.c",)):
    s.engine.assert_("Step", id="s", tool="cc", argv="cc -c a.c")
    s.engine.assert_("Output", name="o", step="s", pathname="o")
    for c in consumes:
        s.engine.assert_("Consumes", step="s", product=c)
    s.engine.pump()


# ── the section is inert until something demands verification ───────────────

def test_the_sig_section_is_omitted_when_nothing_demands_verification(
        s, monkeypatch):
    """Folded by hand rather than asserted: a step nobody demands verification
    of hashes as if the section did not exist.

    DS_IMAGE is cleared, as in test_v2_p6.py: a container may set it.
    """
    import hashlib
    monkeypatch.delenv("DS_IMAGE", raising=False)
    _step(s)
    from build_unit import effects
    h = hashlib.sha256()
    h.update(b"cc -c a.c\0d-cc\0d-a\0tc\0")
    h.update(effects._toolchain(s).encode())
    h.update(b"\0out\0o\0")            # …and nothing at all for sig
    assert step_key(s, "s").digest == h.hexdigest()


def test_the_account_names_the_sig_section_even_when_it_is_empty(s, monkeypatch):
    """The key's account records this section even when it contributes
    nothing, so the record tells "contributed nothing" from "never
    consulted".
    """
    import hashlib
    monkeypatch.delenv("DS_IMAGE", raising=False)
    _step(s)
    parts = dict(step_key(s, "s").parts)
    assert "sig" in parts, "the eleventh section must appear in the account"
    assert parts["sig"] == hashlib.sha256(b"").hexdigest()


# ── …and moves the key the moment one does ──────────────────────────────────

def test_a_verification_demand_moves_the_step_key(s, monkeypatch):
    """The same step keys differently once a demand exists, so the section is
    folded, not only empty.
    """
    monkeypatch.delenv("DS_IMAGE", raising=False)
    _step(s)
    before = step_key(s, "s").digest
    s.engine.assert_("Verify", product="a.c", keyring="kr-2026", method="sigstore")
    s.engine.pump()
    assert step_key(s, "s").digest != before


def test_a_rotated_keyring_moves_the_step_key(s, monkeypatch):
    """Verifying the same bytes against a different keyring is a different
    claim, so a rotation moves the key, and the entry cached before it does not
    answer a lookup after it.
    """
    monkeypatch.delenv("DS_IMAGE", raising=False)
    _step(s)
    s.engine.assert_("Verify", product="a.c", keyring="kr-2026", method="sigstore")
    s.engine.pump()
    first = step_key(s, "s").digest
    # A rotation: same product, same method, new keyring. `Verify` is keyed by
    # product, so this REPLACES the demand rather than coexisting with it.
    s.engine.assert_("Verify", product="a.c", keyring="kr-2027", method="sigstore")
    s.engine.pump()
    assert step_key(s, "s").digest != first, (
        "a keyring rotation that does not move the key is a rotation the cache "
        "can answer around")


def test_the_method_is_part_of_the_demand(s, monkeypatch):
    """Verifying against the same keyring by a weaker method is a weaker claim,
    so it is a different build."""
    monkeypatch.delenv("DS_IMAGE", raising=False)
    _step(s)
    s.engine.assert_("Verify", product="a.c", keyring="kr", method="sigstore")
    s.engine.pump()
    first = step_key(s, "s").digest
    s.engine.assert_("Verify", product="a.c", keyring="kr", method="minisign")
    s.engine.pump()
    assert step_key(s, "s").digest != first


def test_a_demand_on_a_product_this_step_does_not_consume_is_not_in_its_key(
        s, monkeypatch):
    """The join is through Consumes: a step's key folds the demands on what it
    reads, so one dependency's keyring rotation does not move every step's
    key.
    """
    monkeypatch.delenv("DS_IMAGE", raising=False)
    _step(s)
    before = step_key(s, "s").digest
    s.engine.assert_("Verify", product="somebody-elses.tar.gz",
                     keyring="kr", method="sigstore")
    s.engine.pump()
    assert step_key(s, "s").digest == before


def test_sig_pairs_is_sorted_and_frames_its_fields(s):
    """The bytes, directly. Sorted because a key must not depend on the order
    rules happened to fire in; NUL-framed because none of the three fields can
    contain one, which is what makes two different demand sets unable to fold to
    the same bytes.
    """
    s.engine.assert_("Step", id="s", tool="cc", argv="cc -c")
    s.engine.assert_("Consumes", step="s", product="a.c")
    s.engine.assert_("Consumes", step="s", product="cc")
    s.engine.assert_("Verify", product="cc", keyring="k2", method="sigstore")
    s.engine.assert_("Verify", product="a.c", keyring="k1", method="minisign")
    s.engine.pump()
    assert sig_pairs(s.tape, "s") == ["a.c\0minisign\0k1", "cc\0sigstore\0k2"]


# ── the two rules, driven against the REAL scheduler ────────────────────────
#
# `sched` compiles rules/scheduler.ds itself, so these exercise the shipped rules
# rather than a miniature that agrees with them by construction.

VERIFIED_INPUT = """
rule graph:
    Graph
->
    emit Step     logical id: "use" tool: "sh" argv: "true"
    emit Output   logical name: "out" step: "use" pathname: "out"
    emit Consumes logical step: "use" product: "dep.tar.gz"
    emit Verify   logical product: "dep.tar.gz" keyring: "kr-2026" method: "sigstore"
"""


def test_a_consumer_stays_blocked_while_its_verification_has_no_verdict(sched):
    """The no-op guard. A verifier that does nothing produces no fact, so the
    consumer blocks on a positive verdict: no verdict, no run. The build goes
    quiescent and `stalled` names the step.
    """
    s = sched(VERIFIED_INPUT).run("out", leaves=["sh", "dep.tar.gz"])
    assert s.blocked("use"), (
        "a step whose input has a demanded but unanswered verification must not "
        "become Ready")
    assert not s.dispatched("use")
    assert not s.done("use")
    # …and says why. `stalled_on_input` cannot diagnose this one, since the
    # input is a Product, so `stalled_on_verification` does.
    assert s.build_failed("out"), (
        "an unanswered verification must fail the build, not just strand a step")


def test_the_positive_verdict_releases_the_consumer(sched):
    """The other side: a positive verdict unblocks the consumer."""
    s = sched(VERIFIED_INPUT)
    s.eng.assert_("Verified", product="dep.tar.gz", method="sigstore",
                  keyring="kr-2026", identity="CN=upstream")
    s.run("out", leaves=["sh", "dep.tar.gz"])
    assert not s.blocked("use")
    assert s.done("use")


def test_a_negative_verdict_on_a_demanded_product_fails_the_build(sched):
    """A demanded verification that comes back negative reaches BuildFailed,
    so the exit code says so.
    """
    s = sched(VERIFIED_INPUT).request("out", leaves=["sh", "dep.tar.gz"])
    s.eng.assert_("Unverified", product="dep.tar.gz",
                  reason="signature did not validate under kr-2026")
    s.eng.pump()
    assert s.build_failed("out")


def test_a_graph_cannot_assert_its_own_verification():
    """`Verify` and `Unverified` are authorable: a graph may demand
    verification and may state a negative about its own inputs. `Verified`,
    the positive verdict, is not: it is absent from the injected import
    header, so a buildfile emitting it fails to compile.
    """
    from build_unit import loader
    # Parsed into names rather than matched as a substring: "Verified" is a
    # substring of "Unverified".
    names = {n.strip() for n in
             loader.IMPORT_HEADER.split("import", 1)[1].split(",")}
    assert "Verify" in names, "a graph must be able to DEMAND verification"
    assert "Unverified" in names, "…and to state an honest negative"
    assert "Verified" not in names, (
        "a graph must not be able to emit the positive verdict about itself")


UNDEMANDED = """
rule graph:
    Graph
->
    emit Step       logical id: "use" tool: "sh" argv: "true"
    emit Output     logical name: "out" step: "use" pathname: "out"
    emit Consumes   logical step: "use" product: "dep.tar.gz"
    emit Unverified logical product: "dep.tar.gz" reason: "upstream publishes nothing to check"
"""


def test_an_unverified_nobody_demanded_is_recorded_and_green(sched):
    """A subject pinned rather than verified asserts `Unverified`: the fact
    is recorded and the build is green. Joined with a `Verify`, it is a
    failure.
    """
    s = sched(UNDEMANDED).run("out", leaves=["sh", "dep.tar.gz"])
    assert not s.build_failed("out")
    assert s.done("use"), "an undemanded Unverified must not block its consumer"
    assert any(sl.get("product") == "dep.tar.gz"
               for sl in s.facts("Unverified")), "…and it must be in the record"
