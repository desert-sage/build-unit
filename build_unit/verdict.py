# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""The verdict — a run's outcome, read back out of its own record.

`Report`/`CaseFailed` put the failing cases in the `.buildstate`; this reads
them. A driver that summarises a run only when its exit code is non-zero
reports a gate that swallowed its exit code as a pass, so the verdict answers
from the facts, structurally: did the run succeed, which steps failed, which
cases failed, what stalled, what was unsatisfiable.

## It replays the record

The verdict is read by replaying the record the build wrote, not from the
run's tape, so a record that was not written, is truncated or cannot be
replayed gives no verdict.

## JSON

The record is an RFCS fact stream, and reading one needs `pyds`. The JSON is
for a driver that has the standard library alone.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

FORMAT = 1
FILENAME = "verdict.json"


def from_record(record: Path, dsc: bytes) -> dict[str, Any]:
    """Replay `record` and summarise what it says."""
    from .record import replay
    return summarize(replay(record, dsc), record_name=Path(record).name)


def summarize(tape, *, record_name: str = "") -> dict[str, Any]:
    """A tape → the verdict document. Pure: it reads a tape, from a replay
    or built by hand, and no engine or file."""
    roots = sorted(r.slots.get("root", "") for r in tape["BuildRequested"])
    ok_roots = {r.slots.get("root", "") for r in tape["BuildOk"]}
    # A root the harness expands under (`__expand__`, for a buildfile keyed on
    # `BuildRequested`) is a sentinel, not a product, and is never BuildOk, so
    # it is not counted.
    real = [r for r in roots if not r.startswith("__")]

    failed = sorted(
        ({"step": f.slots.get("step", ""), "exit": f.slots.get("exit", 0)}
         for f in tape["Failed"]),
        key=lambda d: d["step"])
    cases = sorted(
        ({"step": c.slots.get("step", ""), "name": c.slots.get("name", ""),
          "message": c.slots.get("message", "")} for c in tape["CaseFailed"]),
        key=lambda d: (d["step"], d["name"]))

    dispatched = {d.slots.get("step", "") for d in tape["Dispatched"]}
    done = {d.slots.get("step", "") for d in tape["Done"]}
    # Warm-start latency, recorded beside the verdict and not gated.
    timing = {p.slots.get("attr", ""): p.slots.get("val", "")
              for p in tape["Provenance"] if p.slots.get("kind") == "timing"}
    return {
        "timing": timing,
        "format": FORMAT,
        "record": record_name,
        "roots": real,
        # Every requested root reached BuildOk. A build can fail with no step
        # failing (an unsatisfiable input, a stall).
        "ok": bool(real) and all(r in ok_roots for r in real),
        "failed_steps": failed,
        "cases": cases,
        "stalled": sorted(s.slots.get("step", "") for s in tape["Stalled"]),
        "unsatisfiable": sorted(u.slots.get("name", "")
                                for u in tape["Unsatisfiable"]),
        "ran": len(dispatched),
        "reused": len(done - dispatched),
    }


def write(path: Path, doc: dict[str, Any]) -> Path:
    """Write the verdict beside the record it came from."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n")
    return p


def render(doc: dict[str, Any]) -> list[str]:
    """The verdict as the lines `--verdict` prints. It takes plain data, so a
    driver without this module can render the same lines."""
    wall = (doc.get("timing") or {}).get("wall_ms")
    lines = [f"verdict: {'OK' if doc.get('ok') else 'FAILED'} "
             f"({doc.get('ran', 0)} ran, {doc.get('reused', 0)} reused"
             + (f", {wall} ms)" if wall else ")")]
    for s in doc.get("failed_steps", ()):
        lines.append(f"  step failed: {s.get('step')} (exit {s.get('exit')})")
    for name in doc.get("stalled", ()):
        lines.append(f"  stalled: {name}")
    for name in doc.get("unsatisfiable", ()):
        lines.append(f"  unsatisfiable input: {name}")
    cases = doc.get("cases", ())
    if cases:
        lines.append(f"  {len(cases)} failing case(s):")
        lines += [f"    FAILED {c.get('name')}  ({c.get('step')})" for c in cases]
    return lines
