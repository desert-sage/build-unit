# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Step sugar: a glob match into an `Obj`, a join against another table, a
negated join, a `Cfg` value test, a fact derived per row, an edge on every
stamp, and the schemas a `table` declares with mutable columns, a multi-line
docstring or a header only.

The expansion is compared as exact text, as in `test_expand_forms.py`: it is
compiled into the `.dsc`, so a layout change moves `dsc_hash` for every
sugared buildfile, and comes with a bump of `expand.VERSION`.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit.expand import SugarError, expand                  # noqa: E402


def chunks(text):
    return [c.strip("\n") for c in text.split("\n\n") if c.strip()]


def rule(*lines):
    return "\n".join(lines)


# ── `each glob` + `row` ─────────────────────────────────────────────────────

GLOB_ROW = """\
each glob rete/*.c m
  row Obj
    obj    {m.dir}/{m.stem}.o
    src    {m.name}
    iflags -I../libds
  extend rete_combined.o
    reads {m.dir}/{m.stem}.o
"""


def test_each_glob_emits_its_pattern_once_and_binds_the_match():
    got = chunks(expand(GLOB_ROW, label="libds.build").text)
    assert got[0] == rule(
        "rule sugar__libds__1:",
        "    Graph",
        "->",
        '    emit Glob logical pattern: "rete/*.c"')
    assert got[1] == rule(
        "rule sugar__libds__2:",
        '    GlobMatch m where m.pattern == "rete/*.c"',
        "->",
        '    emit Obj logical obj: "{m.dir}/{m.stem}.o" src: "{m.name}" iflags: "-I../libds"')
    assert got[2] == rule(
        "rule sugar__libds__3:",
        '    GlobMatch m where m.pattern == "rete/*.c"',
        "->",
        '    emit Consumes logical step: "rete_combined.o" product: "{m.dir}/{m.stem}.o"')


def test_one_glob_fact_however_many_blocks_name_the_pattern():
    """`Glob` is keyed by pattern, and the expansion emits one `Glob` per
    pattern however many blocks name it."""
    src = GLOB_ROW + "\n" + GLOB_ROW.replace("rete_combined.o", "libds.a")
    text = expand(src, label="libds.build").text
    assert text.count('emit Glob logical pattern: "rete/*.c"') == 1


def test_an_interpolated_each_glob_pattern_is_refused():
    """A DS `where` string is not interpolation-eligible ([LGRA.2.9.6.8]), so
    `reads` refuses a composite glob too."""
    with pytest.raises(SugarError) as e:
        expand("each glob {dir}/*.c m\n  row Obj\n    obj {m.stem}.o\n", label="t.build")
    assert "GLOB_COMPOSITE" in e.value.report


def test_a_row_that_reads_no_match_leaves_the_binding_unbound():
    """[LGRA.8.6] — DS refuses a pattern binding nothing references, so a block
    whose body never reads the row binds `bu_m` instead of the author's name."""
    got = chunks(expand("each glob *.c m\n  extend libds.a\n    reads sha256.o\n",
                        label="t.build").text)
    assert '    GlobMatch bu_m where bu_m.pattern == "*.c"' in got[1]


# ── `with` ──────────────────────────────────────────────────────────────────

WITH_JOIN = """\
each glob *.c m
  with no IFlags f where f.stem == m.stem
  row Obj
    obj {m.stem}.o
    src {m.name}
"""


def test_with_appends_its_pattern_after_the_row():
    got = chunks(expand(WITH_JOIN, label="t.build").text)
    assert got[1] == rule(
        "rule sugar__t__2:",
        '    GlobMatch m where m.pattern == "*.c"',
        "    no IFlags f where f.stem == m.stem",
        "->",
        '    emit Obj logical obj: "{m.stem}.o" src: "{m.name}"')


def test_with_carries_a_cfg_value_test():
    """`with` carries a test on a parameter's value, which a COND cannot
    express: a COND tests presence, not equality."""
    src = ('each glob *.cc m\n'
           '  with Cfg r2 where r2.val == "re2"\n'
           '  row ObjCxx\n'
           '    obj {m.stem}.o\n')
    got = chunks(expand(src, label="t.build").text)
    assert '    Cfg r2 where r2.val == "re2"' in got[1]


def test_with_comes_before_the_blocks_it_applies_to():
    src = ("each Book b\n"
           "  extend docs-pack\n"
           "    reads {b.dir}/index.html\n"
           "  with Book o\n")
    with pytest.raises(SugarError) as e:
        expand(src, label="t.build")
    assert "with` lines come before" in e.value.report


def test_nested_each_is_still_not_a_form_but_with_is_the_cross_product():
    """A nested `each` is not a form; `with` joins a second `Book`, a
    `Book × Book` cross product, in one line."""
    src = ("each Book b\n"
           "  with Book o\n"
           '  extend "render {b.dir}"\n'
           "    reads {o.dir}/_inv/objects.inv\n")
    got = chunks(expand(src, label="ds_docs.build").text)
    assert got[0] == rule(
        "rule sugar__ds_docs__1:",
        "    Book b",
        "    Book o",
        "->",
        '    emit Consumes logical step: "render {b.dir}" product: "{o.dir}/_inv/objects.inv"')


# ── `extend every stamp` ────────────────────────────────────────────────────

def test_extend_every_stamp_attaches_to_the_receipt_steps():
    """`extend every stamp` adds an edge to every `Stamp` step. `Stamp`'s
    slot is `step`, not `id`."""
    got = chunks(expand("extend every stamp\n  reads runtime/docker/deps.lock\n",
                        label="formal.build").text)
    assert got[0] == rule(
        "rule sugar__formal__1:",
        "    Stamp bu_s",
        "->",
        '    emit Consumes logical step: "{bu_s.step}" product: "runtime/docker/deps.lock"')


def test_extend_every_stamp_is_top_level_only():
    src = ("each Reported d\n"
           "  extend every stamp\n"
           "    reads x\n")
    with pytest.raises(SugarError) as e:
        expand(src, label="t.build")
    assert "NESTED" in e.value.report


# ── table: mutable columns, a multi-line docstring, header-only ─────────────

MUTABLE = '''\
table IFlags
  """A top-level unit whose include flags differ from the default.
  Keyed by stem: one override per unit."""
  stem iflags:mutable
  dispatcher -I../libds
'''


def test_a_table_declares_a_mutable_column_and_a_multi_line_docstring():
    """A blank line inside a table's docstring does not survive: the region
    scan returns blank lines to DS before a form sees them."""
    got = chunks(expand(MUTABLE, label="libds.build").text)
    assert got[0] == rule(
        "schema IFlags scope logical:",
        '    """A top-level unit whose include flags differ from the default.',
        '  Keyed by stem: one override per unit."""',
        "    stem: String key",
        "    iflags: String mutable")
    assert got[1] == rule(
        "rule sugar__libds__1:",
        "    Graph",
        "->",
        '    emit IFlags logical stem: "dispatcher" iflags: "-I../libds"')


def test_a_header_only_table_is_a_schema_and_asserts_nothing():
    """`ObjCxx`: every fact comes from a rule, so the table has no rows — and a
    rule with no emits would not be DS at all."""
    text = expand("table ObjCxx\n  obj src iflags\n", label="libds.build").text
    assert chunks(text) == [rule(
        "schema ObjCxx scope logical:",
        "    obj: String key",
        "    src: String key",
        "    iflags: String key")]


def test_a_table_for_a_ds_declared_schema_still_needs_rows():
    src = ("schema Obj scope logical:\n"
           "    obj: String key\n"
           "\n"
           "table Obj\n"
           "  obj\n")
    with pytest.raises(SugarError) as e:
        expand(src, label="t.build")
    assert "TABLE_EMPTY" in e.value.report


def test_an_unclosed_docstring_is_refused():
    with pytest.raises(SugarError) as e:
        expand('table T\n  """open\n  a\n', label="t.build")
    assert "UNTERMINATED" in e.value.report
