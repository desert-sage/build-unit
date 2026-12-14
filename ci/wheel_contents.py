#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Build the wheel and refuse it if the package data is not inside.

    python3 ci/wheel_contents.py

`rules/scheduler.ds` is the scheduler, and `dialect/build_unit.yaml` is the
grammar it compiles against: an installed `build_unit` missing either cannot
expand a graph. The files live inside the package, and
`[tool.hatch.build.targets.wheel] packages` takes every file under it; this
builds the wheel and opens it.

It is not a unit test: it builds a wheel, which needs the network for the build
backend. CI runs it on every push.
"""
from __future__ import annotations

import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEST = ROOT / "ci" / ".wheel"          # never /tmp, here or anywhere

# Every non-Python file the package cannot do its job without, by name.
REQUIRED = (
    "build_unit/rules/scheduler.ds",
    "build_unit/rules/partner.ds",       # the scheduler and every partner's program import it
    "build_unit/dialect/build_unit.yaml",
    "build_unit/rules/empty.build",      # the graph of a partner's run alone
)

# The command an installed wheel puts on PATH.
COMMAND = "build"
ENTRY = "build_unit.cli:main"


def main() -> int:
    DEST.mkdir(parents=True, exist_ok=True)
    for stale in DEST.glob("*.whl"):
        # A wheel from an earlier run would be indistinguishable from this
        # one's.
        stale.unlink()
    subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-deps",
                    "-w", str(DEST), str(ROOT)], check=True)

    wheels = sorted(DEST.glob("*.whl"))
    if len(wheels) != 1:
        raise SystemExit(f"wheel_contents: expected one wheel, got {wheels}")
    names = set(zipfile.ZipFile(wheels[0]).namelist())

    missing = [p for p in REQUIRED if p not in names]
    if missing:
        raise SystemExit(
            f"wheel_contents: {wheels[0].name} does not carry {missing}.\n"
            f"These are package DATA — they live under build_unit/ so hatchling "
            f"ships them.")
    # The command (pyproject.toml, [project.scripts]). Read from the wheel's
    # own entry_points.txt, which is what an installer turns into `bin/build`.
    whl = zipfile.ZipFile(wheels[0])
    eps = [n for n in names if n.endswith(".dist-info/entry_points.txt")]
    if len(eps) != 1:
        raise SystemExit(f"wheel_contents: {wheels[0].name} carries no entry_points.txt, "
                         f"so installing it puts no `build` command on PATH")
    text = whl.read(eps[0]).decode("utf-8")
    section = text.partition("[console_scripts]")[2].partition("\n[")[0]
    scripts = {k.strip(): v.strip() for k, _, v in
               (line.partition("=") for line in section.splitlines() if "=" in line)}
    if scripts.get(COMMAND) != ENTRY:
        raise SystemExit(f"wheel_contents: {wheels[0].name}'s console scripts are "
                         f"{scripts}, not {COMMAND} = {ENTRY}")

    print(f"{wheels[0].name} carries:")
    for p in REQUIRED:
        print(f"  {p}")
    print(f"  the command: {COMMAND} = {ENTRY}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
