# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Parse a step's result document into failing cases.

A step's result is an exit code. The per-assertion detail is in the document a
test runner writes, and this puts it in the record.

It takes bytes and a format name and returns the failures; `effects.exec_run`
turns each one into a `CaseFailed` fact. Nothing here touches an engine, a
session or the filesystem.

**Only failures are returned.** The whole document is a declared Output,
digested and cached like any artifact.

**An unparseable document is an error, not an empty result:** a runner that
died before writing valid XML has not reported no failures.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

# A failure message is orientation; the document, a declared Output, is kept
# whole. The case name is what is re-run, so the message is capped rather than
# putting a multi-kilobyte pytest longrepr into a fact slot.
MESSAGE_CAP = 400
ELLIPSIS = " …"


class ReportError(ValueError):
    """The document could not be parsed. Fails the step that declared it."""


@dataclass(frozen=True, slots=True)
class Case:
    """One failing case: the runner's own identifier, and why.

    `name`, matching the `CaseFailed` slot: `case` is reserved (LLEX.9.1), and
    every other identifying slot in `scheduler.ds` is called `name`.
    """

    name: str
    message: str


ATTEST = "attest"


@dataclass(frozen=True, slots=True)
class Attestation:
    """One provenance verdict a step reached about one input.

    `verified` is the claim; the rest is the evidence for it. An UNVERIFIED
    attestation carries a `reason` in `identity`'s place — the field is "what
    this verdict rests on" either way, which is a signer when there is one and
    an explanation when there is not.
    """

    product: str
    verified: bool
    method: str
    keyring: str
    detail: str


def parse_attest(data: bytes | str) -> list[Attestation]:
    """Provenance verdicts from a step's attestation document.

    ## A document

    A step that checks provenance runs inside a recipe, so it cannot assert
    into the engine, and a verdict that existed only in its log could not be
    read back. It writes what it found; the harness turns it into facts;
    `--replay` reproduces them.

    ## The format

    One record per line, tab-separated, `verified` or `unverified` first:

        verified\\tre2\\tsigstore\\tsigstore-trust-root\\thttps://github.com/...
        unverified\\tabseil\\tnone\\t\\tupstream publishes no signature

    Line-oriented and sorted on the way out, for the reason `parse` sorts cases:
    the fact stream is part of what `--replay` reproduces, so a document whose
    order depends on iteration order would put a nondeterministic sequence in
    the record. Tabs rather than JSON because a reason is prose and this keeps
    it one field without quoting rules; tabs cannot appear in the fields
    (`vendor.py` writes a product name, two lock values and a reason it composed
    itself).

    A malformed line raises rather than being skipped: a verdict document that
    half-parses leaves a step's provenance partly unknown, and a Report that
    does not parse fails the step.
    """
    text = data.decode() if isinstance(data, bytes) else data
    out: list[Attestation] = []
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) != 5:
            raise ReportError(
                f"attestation line {n} has {len(parts)} tab-separated field(s), "
                f"expected 5 (verdict, product, method, keyring, detail): {line!r}")
        verdict, product, method, keyring, detail = parts
        if verdict not in ("verified", "unverified"):
            raise ReportError(
                f"attestation line {n} starts {verdict!r}; expected 'verified' "
                f"or 'unverified'. A third word is a verdict nothing knows how "
                f"to record.")
        out.append(Attestation(product=product, verified=verdict == "verified",
                               method=method, keyring=keyring, detail=detail))
    return sorted(out, key=lambda a: a.product)


def parse(data: bytes | str, fmt: str) -> list[Case]:
    """Failing cases from a result document, sorted by case name.

    Sorted because the fact stream is part of what `--replay` reproduces, and a
    document whose element order depends on test-execution order would otherwise
    put a nondeterministic sequence into the record.
    """
    fn = _FORMATS.get(fmt)
    if fn is None:
        raise ReportError(
            f"unknown report format {fmt!r} (known: {sorted(_FORMATS)})")
    return sorted(fn(data), key=lambda c: c.name)


def _clip(text: str) -> str:
    """One line, capped. Newlines become spaces: a fact slot is a string, and a
    message spanning 40 lines makes every rendering of the record unreadable."""
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= MESSAGE_CAP else flat[:MESSAGE_CAP] + ELLIPSIS


def _junit(data: bytes | str) -> list[Case]:
    """JUnit XML — what `pytest --junitxml` and most other runners emit natively.

    `<testcase>` elements carrying a `<failure>` or `<error>` child. A `<skipped>`
    child is NOT a failure, and neither is a bare `<testcase>`.

    The two child tags are kept apart in the message (`error:` vs `failure:`)
    because they mean different things — an assertion that did not hold versus a
    test that never got to assert — and a run of the second kind usually means
    the harness broke rather than the code.

    `classname::name`, the document's own identifier, not a reconstructed
    pytest nodeid: this parses junit from any runner.
    """
    from xml.etree import ElementTree
    try:
        root = ElementTree.fromstring(
            data.decode("utf-8", "replace") if isinstance(data, bytes) else data)
    except ElementTree.ParseError as e:
        raise ReportError(f"not valid junit xml: {e}") from None

    # `iter` rather than a path: pytest writes <testsuites><testsuite>…, other
    # runners write a bare <testsuite>, and some nest suites per class.
    cases = []
    for tc in root.iter("testcase"):
        bad = [(tag, el) for tag in ("failure", "error")
               for el in tc.findall(tag)]
        if not bad:
            continue
        cls, name = tc.get("classname", ""), tc.get("name", "")
        parts = []
        for tag, el in bad:
            why = el.get("message") or (el.text or "")
            parts.append(f"{tag}: {_clip(why)}" if why else tag)
        cases.append(Case(f"{cls}::{name}" if cls else name,
                          _clip("; ".join(parts))))
    return cases


def _pytest_json(data: bytes | str) -> list[Case]:
    """`pytest --json-report` (the pytest-json-report plugin).

    Carries the pytest nodeid, the identifier a `-k` or a re-run takes.
    """
    try:
        doc = json.loads(data)
    except (ValueError, TypeError) as e:
        raise ReportError(f"not valid pytest json: {e}") from None
    if not isinstance(doc, dict) or not isinstance(doc.get("tests"), list):
        raise ReportError(
            "pytest json has no `tests` array (is this a --json-report file?)")

    cases = []
    for t in doc["tests"]:
        if not isinstance(t, dict) or t.get("outcome") != "failed":
            continue
        # The longrepr lives under whichever phase failed; `call` is the common
        # one, but a fixture that raises fails in `setup` and there is no `call`
        # section at all.
        why = ""
        for phase in ("call", "setup", "teardown"):
            section = t.get(phase)
            if isinstance(section, dict) and section.get("longrepr"):
                why = str(section["longrepr"])
                break
        cases.append(Case(str(t.get("nodeid", "")), _clip(why)))
    return cases


_FORMATS = {"junit": _junit, "pytest-json": _pytest_json}


def formats() -> frozenset[str]:
    """The format names a `Report` may declare."""
    return frozenset(_FORMATS)
