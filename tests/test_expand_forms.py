# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Step sugar: what each form expands to, exactly — and that it compiles.

The expansion is compared as exact text: it is compiled into the `.dsc`, so a
change to its layout moves `dsc_hash` for every sugared buildfile, and comes
with a bump of `expand.VERSION`.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit.expand import SugarError, expand                              # noqa: E402


def chunks(text):
    """The expansion as its rules and schemas, blank-line separated."""
    return [c.strip("\n") for c in text.split("\n\n") if c.strip()]


def rule(*lines):
    return "\n".join(lines)


FORMAL = """\
param alloy_jar = /opt/alloy/alloy.jar

step alloy.stamp
  stamp
  require amd64 linux
  run     python3 ci/check_alloy.py formal/alloy
  env     ALLOY_JAR={alloy_jar}
  reads   ci/check_alloy.py {alloy_jar} javac java formal/alloy/*.als
"""

FORMAL_PARAM = rule(
    "rule sugar__formal__1:",
    "    Graph",
    "->",
    '    emit ParamDefault logical name: "alloy_jar" val: "/opt/alloy/alloy.jar" prefix: "" suffix: ""')
FORMAL_STEP = rule(
    "rule sugar__formal__2:",
    "    Graph",
    '    Cfg bu_alloy_jar where bu_alloy_jar.name == "alloy_jar"',
    "->",
    '    emit Step logical id: "alloy.stamp" tool: "python3" require: "amd64 linux" argv: "python3 ci/check_alloy.py formal/alloy"',
    '    emit Output logical name: "alloy.stamp" step: "alloy.stamp" pathname: "alloy.stamp"',
    '    emit Stamp logical step: "alloy.stamp"',
    '    emit Env logical step: "alloy.stamp" name: "ALLOY_JAR" val: "{bu_alloy_jar.val}"',
    '    emit Consumes logical step: "alloy.stamp" product: "ci/check_alloy.py"',
    '    emit Consumes logical step: "alloy.stamp" product: "{bu_alloy_jar.val}"',
    '    emit Consumes logical step: "alloy.stamp" product: "javac"',
    '    emit Consumes logical step: "alloy.stamp" product: "java"',
    '    emit Glob logical pattern: "formal/alloy/*.als"')
FORMAL_GLOB = rule(
    "rule sugar__formal__2__glob1:",
    '    GlobMatch bu_m where bu_m.pattern == "formal/alloy/*.als"',
    "->",
    '    emit Consumes logical step: "alloy.stamp" product: "{bu_m.name}"')


def test_the_specification_worked_example_exactly():
    """The worked example, down to the blank lines: each block's rules are separated by one
    empty line and followed by one, and the DS region's own empty lines stay."""
    exp = expand(FORMAL, label="formal/formal.build")
    expected = "\n".join([FORMAL_PARAM, "", "", FORMAL_STEP, "", FORMAL_GLOB, "", ""])
    assert exp.text == expected
    assert exp.has_sugar and exp.params == {"alloy_jar": ("/opt/alloy/alloy.jar", "", "")}


KITCHEN = """\
param cc = gcc

step obj.o
  require amd64 linux
  effect  external
  run     {cc} -c -o {{outputs}} a.c
  reads   a.c "b[1].h"
  makes   obj = out/obj.o
  stamp
  cwd     runtime
  env     "CFLAGS=-O2 -g"
  stdout  obj.log
  stderr  obj.err
  report  junit obj.junit.xml
"""


def test_every_step_keyword_in_emit_order():
    """The keywords' emit order, `tool` from a Cfg-resolved `{cc}`, a harness
    placeholder through `{{…}}`, a quoted token never glob-detected, and
    `stamp` with a `makes` adding no Output of its own."""
    got = chunks(expand(KITCHEN, label="k.build").text)
    assert got[1] == rule(
        "rule sugar__k__2:",
        "    Graph",
        '    Cfg bu_cc where bu_cc.name == "cc"',
        "->",
        '    emit Step logical id: "obj.o" tool: "{bu_cc.val}" require: "amd64 linux" effect: "external" argv: "{bu_cc.val} -c -o {{outputs}} a.c"',
        '    emit Output logical name: "obj" step: "obj.o" pathname: "out/obj.o"',
        '    emit Stamp logical step: "obj.o"',
        '    emit Workdir logical step: "obj.o" dir: "runtime"',
        '    emit Env logical step: "obj.o" name: "CFLAGS" val: "-O2 -g"',
        '    emit Capture logical step: "obj.o" stream: "stdout" output: "obj.log"',
        '    emit Capture logical step: "obj.o" stream: "stderr" output: "obj.err"',
        '    emit Report logical step: "obj.o" format: "junit" output: "obj.junit.xml"',
        '    emit Consumes logical step: "obj.o" product: "a.c"',
        '    emit Consumes logical step: "obj.o" product: "b[1].h"')
    assert len(got) == 2


def test_an_undeclared_parameter_is_required():
    """no `param`, so `{version}` is a `Parameter` — the step exists only
    when `-D version` is given."""
    got = chunks(expand("step w\n  run make {version}\n", label="w.build").text)
    assert got == [rule(
        "rule sugar__w__1:",
        "    Graph",
        '    Parameter bu_version where bu_version.name == "version"',
        "->",
        '    emit Step logical id: "w" tool: "make" argv: "make {bu_version.val}"')]


EACH = """\
each Test t when runner unless leak_lane where t.vg == "yes"
  step {t.name}.stamp
    stamp
    tool  {t.name}
    run   {runner} ./{t.name}
    reads {t.name}
"""


def test_each_with_conditions_and_a_where():
    got = chunks(expand(EACH, label="test.build").text)
    assert got == [rule(
        "rule sugar__test__1:",
        '    Test t where t.vg == "yes"',
        '    Parameter bu_when_runner where bu_when_runner.name == "runner"',
        '    no Parameter bu_unless_leak_lane where bu_unless_leak_lane.name == "leak_lane"',
        '    Parameter bu_runner where bu_runner.name == "runner"',
        "->",
        '    emit Step logical id: "{t.name}.stamp" tool: "{t.name}" argv: "{bu_runner.val} ./{t.name}"',
        '    emit Output logical name: "{t.name}.stamp" step: "{t.name}.stamp" pathname: "{t.name}.stamp"',
        '    emit Stamp logical step: "{t.name}.stamp"',
        '    emit Consumes logical step: "{t.name}.stamp" product: "{t.name}"')]


BOOKS = """\
each Book b
  step "render {b.dir}"
    tool  sh
    run   jupyter-book build --all {b.dir}
    reads glob {b.md_glob}
    makes {b.dir}/_build/html/index.html
  extend docs-pack
    reads {b.dir}/_build/html/index.html
  extend docs-link-gate
    reads scripts/docs_link_gate.py
"""


def test_a_row_glob_an_extend_and_a_bare_row_pattern():
    got = chunks(expand(BOOKS, label="docs.build").text)
    assert got == [
        rule("rule sugar__docs__1:",
             "    Book b",
             "->",
             '    emit Step logical id: "render {b.dir}" tool: "sh" argv: "jupyter-book build --all {b.dir}"',
             '    emit Output logical name: "{b.dir}/_build/html/index.html" step: "render {b.dir}" pathname: "{b.dir}/_build/html/index.html"',
             '    emit Glob logical pattern: "{b.md_glob}"'),
        rule("rule sugar__docs__1__glob1:",
             "    Book b",
             "    GlobMatch bu_m where bu_m.pattern == b.md_glob",
             "->",
             '    emit Consumes logical step: "render {b.dir}" product: "{bu_m.name}"'),
        rule("rule sugar__docs__2:",
             "    Book b",
             "->",
             '    emit Consumes logical step: "docs-pack" product: "{b.dir}/_build/html/index.html"'),
        # nothing in this one reads `b`, so the pattern is written bare
        # ([LGRA.8.6] refuses an unreferenced binding)
        rule("rule sugar__docs__3:",
             "    Book",
             "->",
             '    emit Consumes logical step: "docs-link-gate" product: "scripts/docs_link_gate.py"'),
    ]


MIXED = """\
graph concurrent

fileset src
  a/*.c  b.h
  @hdr

fileset hdr
  inc/*.h

step lib
  run   make lib
  reads @src

extend every step when sde
  env SOURCE_DATE_EPOCH={sde}

table Row
  \"\"\"One row.\"\"\"
  name  kind
  x     ""
  y     "{{literal}}"
"""


def test_graph_fileset_every_step_and_a_declared_table():
    got = chunks(expand(MIXED, label="f.build").text)
    assert got == [
        rule("rule sugar__f__1:", "    Graph", "->",
             '    emit Concurrent logical id: "graph"'),
        rule("rule sugar__f__2:", "    Graph", "->",
             '    emit Step logical id: "lib" tool: "make" argv: "make lib"',
             '    emit Consumes logical step: "lib" product: "b.h"',
             '    emit Glob logical pattern: "a/*.c"',
             '    emit Glob logical pattern: "inc/*.h"'),
        rule("rule sugar__f__2__glob1:",
             '    GlobMatch bu_m where bu_m.pattern == "a/*.c"', "->",
             '    emit Consumes logical step: "lib" product: "{bu_m.name}"'),
        rule("rule sugar__f__2__glob2:",
             '    GlobMatch bu_m where bu_m.pattern == "inc/*.h"', "->",
             '    emit Consumes logical step: "lib" product: "{bu_m.name}"'),
        rule("rule sugar__f__3:",
             "    Step bu_s",
             '    Parameter bu_when_sde where bu_when_sde.name == "sde"',
             '    Parameter bu_sde where bu_sde.name == "sde"',
             "->",
             '    emit Env logical step: "{bu_s.id}" name: "SOURCE_DATE_EPOCH" val: "{bu_sde.val}"'),
        # A one-line docstring is written as `unparse` writes one: quoted
        # once. The source's `\"\"\"…\"\"\"` is the same docstring.
        rule("schema Row scope logical:",
             '    "One row."',
             "    name: String key",
             "    kind: String key"),
        # `{{…}}` is a literal brace and is escaped on output, in a cell
        # as anywhere else. A bare `{literal}` here is not this — it is a
        # parameter reference, and an undeclared one is refused
        # (test_a_cell_may_not_reference_an_undeclared_parameter).
        rule("rule sugar__f__4:", "    Graph", "->",
             '    emit Row logical name: "x" kind: ""',
             '    emit Row logical name: "y" kind: "{{literal}}"'),
    ]


def test_a_table_fills_a_schema_declared_in_ds():
    src = ("schema Pair scope logical:\n"
           "    a: String key\n"
           "    b: String mutable\n"
           "\n"
           "table Pair\n"
           "  b    a\n"
           "  one  two\n")
    got = chunks(expand(src, label="p.build").text)
    assert got[-1] == rule("rule sugar__p__1:", "    Graph", "->",
                           '    emit Pair logical b: "one" a: "two"')
    assert sum(c.startswith("schema Pair") for c in got) == 1


def test_an_each_glob_pattern_need_not_hold_a_metacharacter():
    """A single-file glob is a GlobMatch, not a `reads`.

    `reads glob FILE` accepts a pattern with no `*`, `?` or `[`, so `each
    glob` does too: the sugar does not refuse in one position what it allows
    in another. A `reads` would consume the file unconditionally; a
    single-file glob is switched in and out by a parameter as every other glob
    is.
    """
    got = chunks(expand("each glob port/stub.c m\n"
                        "  with Cfg r2 where r2.val == \"stub\"\n"
                        "  row Obj\n"
                        "    obj port/{m.stem}.o\n"
                        "    src {m.name}\n", label="l.build").text)
    assert got == [
        rule("rule sugar__l__1:",
             "    Graph",
             "->",
             '    emit Glob logical pattern: "port/stub.c"'),
        rule("rule sugar__l__2:",
             '    GlobMatch m where m.pattern == "port/stub.c"',
             '    Cfg r2 where r2.val == "stub"',
             "->",
             '    emit Obj logical obj: "port/{m.stem}.o" src: "{m.name}"'),
    ]


def test_a_cell_reads_a_declared_parameter():
    """A cell lands in an emit slot, which is interpolation-eligible, so
    `{jar}` in a cell reads the declared parameter `jar`, not a file literally
    named `{jar}`.
    """
    got = chunks(expand("param jar = /opt/a.jar\n\n"
                        "table Lane\n"
                        "  name   path\n"
                        "  alloy  {jar}\n", label="l.build").text)
    assert got[-1] == rule(
        "rule sugar__l__2:",
        "    Graph",
        '    Cfg bu_jar where bu_jar.name == "jar"',
        "->",
        '    emit Lane logical name: "alloy" path: "{bu_jar.val}"')


def test_a_cell_may_not_reference_an_undeclared_parameter():
    """A cell may reference only a declared parameter.

    In a `step` body an undeclared reference becomes a `Parameter` pattern, so
    the rule fires only under `-D`. A table row is data other rules join
    against, so a cell's undeclared reference is refused rather than making the
    row depend on a flag.
    """
    with pytest.raises(SugarError) as e:
        expand("table Lane\n  name   path\n  alloy  {jar}\n", label="l.build")
    assert [d.code for d in e.value.diags] == ["PARAM_UNDECLARED"]


def test_a_fileset_member_reads_a_declared_parameter_and_a_glob_still_cannot():
    """A fileset member's template.

    A plain member becomes a `Consumes product:` slot and interpolates. A glob
    member lands in a DS `where` string, which is not an interpolation-eligible
    position ([LGRA.2.9.6.8]), so the brace stays literal there.
    """
    got = chunks(expand("param root = /opt\n\n"
                        "fileset src\n"
                        "  {root}/a.c  gen/*.c\n\n"
                        "step lib\n"
                        "  run   make\n"
                        "  reads @src\n", label="s.build").text)
    assert got[1] == rule(
        "rule sugar__s__2:",
        "    Graph",
        '    Cfg bu_root where bu_root.name == "root"',
        "->",
        '    emit Step logical id: "lib" tool: "make" argv: "make"',
        '    emit Consumes logical step: "lib" product: "{bu_root.val}/a.c"',
        '    emit Glob logical pattern: "gen/*.c"')


def test_a_required_parameter_gates_the_glob_rule_too():
    """the glob rule keeps a required Parameter even when it does not read
    it, or a step that does not exist would still collect Consumes edges."""
    got = chunks(expand("step w\n  run make {version}\n  reads src/*.c\n",
                        label="w.build").text)
    assert got[1] == rule(
        "rule sugar__w__1__glob1:",
        '    Parameter bu_version where bu_version.name == "version"',
        '    GlobMatch bu_m where bu_m.pattern == "src/*.c"',
        "->",
        '    emit Consumes logical step: "w" product: "{bu_m.name}"')


# ── block docstrings ─────────────────────────────────────────────────────────

DOCSTRINGS = '''\
step a.o
  "Compile every source into a.o."
  run   cc -c -o a.o a.c
  reads *.c

extend a.o
  """Every object reads the shared header,
  which every source includes."""
  reads common.h
'''


def test_a_step_docstring_is_the_docstring_of_each_rule_it_expands_to():
    got = chunks(expand(DOCSTRINGS, label="d.build").text)
    assert got[0] == rule(
        "rule sugar__d__1:",
        '    "Compile every source into a.o."',
        "    Graph",
        "->",
        '    emit Step logical id: "a.o" tool: "cc" argv: "cc -c -o a.o a.c"',
        '    emit Glob logical pattern: "*.c"')
    assert got[1] == rule(
        "rule sugar__d__1__glob1:",
        '    "Compile every source into a.o."',
        '    GlobMatch bu_m where bu_m.pattern == "*.c"',
        "->",
        '    emit Consumes logical step: "a.o" product: "{bu_m.name}"')


def test_an_extend_docstring_may_run_over_several_lines():
    got = chunks(expand(DOCSTRINGS, label="d.build").text)
    assert got[2] == rule(
        "rule sugar__d__2:",
        '    """Every object reads the shared header,',
        '  which every source includes."""',
        "    Graph",
        "->",
        '    emit Consumes logical step: "a.o" product: "common.h"')


def test_a_block_without_a_docstring_expands_to_rules_without_one():
    got = chunks(expand("step b.o\n  run cc -c b.c\n", label="d.build").text)
    assert got == [rule("rule sugar__d__1:", "    Graph", "->",
                        '    emit Step logical id: "b.o" tool: "cc" argv: "cc -c b.c"')]


def test_an_unclosed_block_docstring_is_refused():
    with pytest.raises(SugarError) as e:
        expand('step a.o\n  """never closed\n  run cc -c a.c\n', label="d.build")
    assert [d.code for d in e.value.diags] == ["UNTERMINATED"]


# ── and it compiles ──────────────────────────────────────────────────────────

SCHEMAS = """\
schema Test scope logical:
    name: String key
    vg: String key

schema Book scope logical:
    dir: String key
    md_glob: String key

"""


@pytest.fixture(scope="module")
def dialect_name():
    pytest.importorskip("pyds")
    from build_unit.cli import DIALECT_FILE
    from build_unit.loader import register_dialect
    return register_dialect(DIALECT_FILE)


@pytest.mark.parametrize("src", [FORMAL, KITCHEN, SCHEMAS + EACH, SCHEMAS + BOOKS, MIXED,
                                 DOCSTRINGS],
                         ids=["formal", "kitchen", "each", "books", "mixed", "docstrings"])
def test_the_expansion_compiles(src, dialect_name):
    from build_unit.cli import RULES_DIR
    from build_unit.loader import compile_source
    exp = expand(src, label="t.build")
    out = compile_source(exp.text, label="t.build", dialect_name=dialect_name,
                         search_paths=[RULES_DIR])
    assert out.dsc
