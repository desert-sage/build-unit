# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Step sugar: every expander diagnostic, with its line.

One input per code, so a code nothing can produce fails a test.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit.expand import SugarError, expand                  # noqa: E402

CASES = [
    ("CR", "step a\r\n  run x\n", 1),
    ("TAB", "step a\n\trun x\n", 2),
    ("INDENT", "each T t\n    step a\n      run x\n  step b\n    run y\n", 4),
    ("QUOTE", 'step a\n  run x\n  reads a"b\n', 3),
    ("ESCAPE", 'step a\n  run x\n  reads "a\\qb"\n', 3),
    ("UNTERMINATED", 'step a\n  run x\n  reads "ab\n', 3),
    ("BRACE", "step a\n  run echo {\n", 2),
    ("KEYWORD", "step a\n  run x\n  frobnicate y\n", 3),
    ("NO_RUN", "step a\n  reads x\n", 1),
    ("REPEATED", "step a\n  run x\n  run y\n", 3),
    ("EFFECT", "step a\n  run x\n  effect impure\n", 3),
    ("EXTEND_DEFINES", "extend a\n  run x\n", 2),
    ("NESTED", "each T t\n  param x = 1\n", 2),
    ("GLOB_COMPOSITE", "step a\n  run x\n  reads src/{v}/*.c\n", 3),
    ("GLOB_COMPOSITE", "each T t\n  step a\n    run x\n    reads glob {t.dir}/*.c\n", 4),
    ("ROW_OUTSIDE_EACH", "step a\n  run echo {t.name}\n", 2),
    ("ROW_UNKNOWN", "each T t\n  step a\n    run echo {u.name}\n", 3),
    ("RESERVED_VAR", "each T bu_x\n  step a\n    run x\n", 1),
    ("RESERVED_RULE", 'rule sugar__x:\n    Graph\n->\n    emit Stamp logical step: "a"\nstep a\n  run x\n', 1),
    ("TABLE_ARITY", "table T\n  a b\n  x\n", 3),
    # A header with no rows declares the schema, so it is an error only
    # where the schema is declared in DS and the table adds nothing.
    ("TABLE_EMPTY", "schema T scope logical:\n    a: String key\ntable T\n  a\n", 3),
    ("TABLE_HEADER", "schema T scope logical:\n    a: String key\ntable T\n  b\n  x\n", 4),
    ("TABLE_TYPE", "schema T scope logical:\n    a: Int key\ntable T\n  a\n  1\n", 3),
    ("TABLE_DOC", 'schema T scope logical:\n    a: String key\ntable T\n  """d"""\n  a\n  x\n', 4),
    ("TABLE_DUPLICATE", "table T\n  a\n  x\ntable T\n  a\n  y\n", 4),
    ("FILESET_UNKNOWN", "step a\n  run x\n  reads @nope\n", 3),
    ("FILESET_CYCLE", "fileset a\n  @b\nfileset b\n  @a\nstep s\n  run x\n  reads @a\n", None),
    ("FILESET_UNUSED", "fileset a\n  x\n", 1),
    ("PARAM_DUPLICATE", "param a = 1\nparam a = 2\n", 2),
    ("GRAPH", "graph fast\n", 1),
    ("DUPLICATE_STEP", "step a\n  run x\nstep a\n  run y\n", 3),
    ("HEADER", "step\n  run x\n", 1),
    ("HEADER", "step a\n  run x\n  env NOEQUALS\n", 3),
    ("HEADER", "step a\n  run x\n  makes a = b c\n", 3),
    ("HEADER", "param a\n", 1),
]


@pytest.mark.parametrize("code,src,line", CASES,
                         ids=[f"{c}-{i}" for i, (c, _, _) in enumerate(CASES)])
def test_each_diagnostic_fires_at_its_line(code, src, line):
    with pytest.raises(SugarError) as e:
        expand(src, label="t.build")
    hits = [d for d in e.value.diags if d.code == code]
    assert hits, f"expected {code}, got {[(d.code, d.line) for d in e.value.diags]}"
    if line is not None:
        assert any(d.line == line for d in hits), [(d.code, d.line) for d in hits]


def test_every_error_in_a_file_is_reported_at_once():
    src = "step a\n  frobnicate\nstep b\n  run echo {\n"
    with pytest.raises(SugarError) as e:
        expand(src, label="t.build")
    assert {d.code for d in e.value.diags} >= {"KEYWORD", "NO_RUN", "BRACE"}


def test_the_report_names_the_file_line_and_code():
    with pytest.raises(SugarError) as e:
        expand("step a\n  run x\n  frobnicate y\n", label="ci/x.build")
    first = e.value.report.splitlines()[0]
    assert first.startswith("ci/x.build:3:3: BU_SUGAR_KEYWORD:"), first
    assert "  frobnicate y" in e.value.report


def test_a_literal_brace_is_not_an_error():
    exp = expand("step a\n  run sh -c 'echo ${{HOME}}'\n", label="t.build")
    assert "argv: \"sh -c 'echo ${{HOME}}'\"" in exp.text
