# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Step sugar: the tripwire for DS claiming a head word.

A sugared buildfile is unambiguous only while DS has no top-level form spelled
like a head word. DS refuses a reserved word as a slot name ([LLEX.9.5]), so
compiling a schema whose slots are the head words fails once the pinned
compiler reserves one.
"""
import sys
from pathlib import Path

import pytest

pytest.importorskip("pyds")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit.cli import DIALECT_FILE, RULES_DIR                # noqa: E402
from build_unit.expand import HEADS                               # noqa: E402
from build_unit.loader import compile_source, register_dialect    # noqa: E402


def test_no_head_word_is_reserved_by_the_pinned_compiler():
    src = "schema HeadWords scope logical:\n" + "".join(
        f"    {w}: String key\n" for w in HEADS)
    compile_source(src, label="heads.build",
                   dialect_name=register_dialect(DIALECT_FILE),
                   search_paths=[RULES_DIR])
