#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""run_tests.py — the build-unit test suite: pytest over tests/, in this
interpreter, which needs pyds and pytest. test.build's step runs it; it also
runs standalone, from any directory.

Every skip is printed with its reason. Writes `build_tests.junit.xml`, which
`test.build` declares as a `Report`: the harness parses it into one
`CaseFailed` fact per failing case, so a red run names the failing tests.
pytest writes it whether the run passed or failed.
"""
import os
import subprocess
import sys
from pathlib import Path

REPORT = "build_tests.junit.xml"


def main() -> int:
    os.chdir(Path(__file__).resolve().parents[1])          # the repository root
    return subprocess.run(
        [sys.executable, "-m", "pytest", "tests/", "-q", "-rs",
         f"--junitxml={REPORT}"]).returncode


if __name__ == "__main__":
    sys.exit(main())
