# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""The result-document parser.

Bytes in, cases out: no engine, no filesystem. The cases include a runner that
died half way through writing its XML and a fixture that failed before the test
body ran.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit.report import (MESSAGE_CAP, ReportError,  # noqa: E402
                               formats, parse)

# What `pytest --junitxml` actually writes: a <testsuites> wrapper, a passing
# case with no children, a failure, an error, and a skip.
JUNIT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testsuite name="pytest" errors="1" failures="1" skipped="1" tests="4">
    <testcase classname="tests.test_a" name="test_ok" time="0.01"/>
    <testcase classname="tests.test_a" name="test_bad" time="0.02">
      <failure message="assert 1 == 2">E   assert 1 == 2</failure>
    </testcase>
    <testcase classname="tests.test_b" name="test_boom" time="0.00">
      <error message="fixture blew up">Traceback (most recent call last)</error>
    </testcase>
    <testcase classname="tests.test_b" name="test_skipped" time="0.00">
      <skipped message="needs a board"/>
    </testcase>
  </testsuite>
</testsuites>
"""

PYTEST_JSON = """{
  "tests": [
    {"nodeid": "tests/test_a.py::test_ok", "outcome": "passed"},
    {"nodeid": "tests/test_a.py::test_bad", "outcome": "failed",
     "call": {"longrepr": "assert 1 == 2"}},
    {"nodeid": "tests/test_b.py::test_fixture", "outcome": "failed",
     "setup": {"longrepr": "fixture blew up"}},
    {"nodeid": "tests/test_b.py::test_skipped", "outcome": "skipped"}
  ]
}"""


# ── junit ───────────────────────────────────────────────────────────────────

def test_only_failures_and_errors_become_cases():
    """Passing and skipped cases add no fact. Four cases in, two out."""
    cases = parse(JUNIT, "junit")
    assert [c.name for c in cases] == ["tests.test_a::test_bad",
                                       "tests.test_b::test_boom"]


def test_failure_and_error_are_told_apart():
    """A failure is an assertion that did not hold; an error is a test that
    never got to assert. The message says which."""
    by_case = {c.name: c.message for c in parse(JUNIT, "junit")}
    assert by_case["tests.test_a::test_bad"].startswith("failure: ")
    assert by_case["tests.test_b::test_boom"].startswith("error: ")
    assert "assert 1 == 2" in by_case["tests.test_a::test_bad"]


def test_cases_are_sorted_so_the_record_is_reproducible():
    """Cases come out sorted, not in document order, which follows
    execution order: `--replay` reproduces the fact stream."""
    def doc(*names):
        body = "".join(f'<testcase name="{n}"><failure message="x"/></testcase>'
                       for n in names)
        return f"<testsuite>{body}</testsuite>"
    forward = [c.name for c in parse(doc("a", "b", "c"), "junit")]
    reverse = [c.name for c in parse(doc("c", "b", "a"), "junit")]
    assert forward == reverse == ["a", "b", "c"]


def test_a_bare_testsuite_root_parses():
    """pytest writes <testsuites><testsuite>; ctest and others write a bare
    <testsuite>. `iter` rather than a path is what makes both work."""
    bare = """<testsuite name="ctest" tests="1">
      <testcase classname="suite" name="t"><failure message="nope"/></testcase>
    </testsuite>"""
    assert [c.name for c in parse(bare, "junit")] == ["suite::t"]


def test_a_classless_case_keeps_its_bare_name():
    doc = '<testsuite><testcase name="lonely"><failure message="x"/></testcase></testsuite>'
    assert [c.name for c in parse(doc, "junit")] == ["lonely"]


def test_a_truncated_document_raises_rather_than_reporting_zero_failures():
    """Invalid XML, as a runner killed mid-write leaves, raises rather than
    reading as no failures."""
    with pytest.raises(ReportError):
        parse(JUNIT[:len(JUNIT) // 2], "junit")


def test_bytes_and_str_are_both_accepted():
    """The harness reads bytes off disk; a test hands a str."""
    assert parse(JUNIT.encode(), "junit") == parse(JUNIT, "junit")


# ── pytest-json ─────────────────────────────────────────────────────────────

def test_pytest_json_carries_the_real_nodeid():
    """A case is named by its pytest node id, the identifier a re-run
    takes."""
    assert [c.name for c in parse(PYTEST_JSON, "pytest-json")] == [
        "tests/test_a.py::test_bad", "tests/test_b.py::test_fixture"]


def test_a_setup_failure_still_carries_its_message():
    """A fixture that raises fails in `setup` and has no `call` section; the
    case's message is the setup failure's."""
    by_case = {c.name: c.message for c in parse(PYTEST_JSON, "pytest-json")}
    assert by_case["tests/test_b.py::test_fixture"] == "fixture blew up"


@pytest.mark.parametrize("bad", ['{"summary": {}}', "[]", "not json at all"])
def test_json_that_is_not_a_report_raises(bad):
    with pytest.raises(ReportError):
        parse(bad, "pytest-json")


# ── the surface ─────────────────────────────────────────────────────────────

def test_an_unknown_format_is_an_error_not_an_empty_result():
    """An unknown `format:` fails the step."""
    with pytest.raises(ReportError, match="junit"):   # names what it does know
        parse(JUNIT, "juint")


def test_the_declared_formats_are_the_implemented_ones():
    assert formats() == {"junit", "pytest-json"}


def test_a_long_message_is_capped_and_flattened():
    """A long message is flattened to one line and capped. The case name is
    kept whole, and the document is kept as a declared Output."""
    doc = ('<testsuite><testcase name="t"><failure message="%s"/></testcase>'
           '</testsuite>' % ("x\ny " * 500))
    msg = parse(doc, "junit")[0].message
    assert "\n" not in msg
    assert len(msg) <= MESSAGE_CAP + 32    # + the "failure: " prefix and ellipsis


# ── attestations ───────────────────────────────────────────────
#
# A step that reaches a provenance verdict runs inside a recipe and cannot
# assert it, so it writes a document and the harness turns it into facts.

def test_an_attestation_parses_into_verdicts():
    from build_unit.report import parse_attest
    doc = ("verified\tre2\tsigstore\tsigstore-trust-root\t"
           "https://github.com/google/re2/.github/workflows/release.yml@refs/tags/2024-07-02\n"
           "unverified\tabseil\tnone\t\tsig=none: upstream publishes nothing\n")
    got = parse_attest(doc)
    assert [a.product for a in got] == ["abseil", "re2"], "sorted by product"
    re2 = got[1]
    assert re2.verified and re2.method == "sigstore"
    assert re2.keyring == "sigstore-trust-root"
    assert re2.detail.endswith("@refs/tags/2024-07-02")
    assert not got[0].verified and "publishes nothing" in got[0].detail


def test_attestations_sort_so_the_fact_stream_replays():
    """Same rule `parse` follows: the fact stream is part of what --replay
    reproduces, so a document whose order followed iteration order would put a
    nondeterministic sequence into the record."""
    from build_unit.report import parse_attest
    doc = "".join(f"unverified\t{n}\tnone\t\twhy\n" for n in ("z", "a", "m"))
    assert [a.product for a in parse_attest(doc)] == ["a", "m", "z"]


def test_a_malformed_attestation_line_raises_rather_than_being_skipped():
    """A malformed attestation line raises rather than being skipped, so the
    step fails as for any unparseable Report."""
    from build_unit.report import parse_attest
    with pytest.raises(ReportError, match="tab-separated"):
        parse_attest("verified\tre2\tsigstore\n")


def test_an_unknown_verdict_word_is_refused():
    """A verdict is `verified` or `unverified`; any other word is
    refused."""
    from build_unit.report import parse_attest
    with pytest.raises(ReportError, match="expected 'verified'"):
        parse_attest("probably\tre2\tsigstore\tkr\tdetail\n")
