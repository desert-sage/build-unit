# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""`python3 -m build_unit …` — the command line without an install step.

An installed wheel runs `cli.main` as `build` (pyproject.toml,
`[project.scripts]`). This runs the same `main` from a bare checkout, with no
install: `PYTHONPATH=build_unit python3 -m build_unit ci.build gate-all.stamp`,
which is the situation a CI bootstrapping itself from a checkout is in.
"""
import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
