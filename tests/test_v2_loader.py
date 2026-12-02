# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""The loader — the compile, and what the ruleset declared.

`pyds` has no service enumeration on Engine, so the registry check reads the
compiled artefact's ServiceDef atoms.
"""
import sys
from pathlib import Path

import pytest

pytest.importorskip("pyds")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit.cli import DIALECT_FILE, RULES_DIR                # noqa: E402
from build_unit import Registry                                    # noqa: E402
from build_unit.loader import (BUILD_SUFFIXES, compile_file,       # noqa: E402
                               compile_source, find_build_files)

BUILD_DIR = Path(__file__).resolve().parents[1]
DIALECT_YAML = DIALECT_FILE
# Every build file imports the scheduler (`loader.IMPORT_HEADER` injects the
# line), so compiling one needs the rules directory on the search path.
RULES = [RULES_DIR]
# What that import brings into the effect surface.
SCHEDULER_SERVICES = {"cache.key", "exec.run", "glob.expand"}

SRC = """
service work.do:
    "Do the work for `item`."
    kwarg item: String
    no response

service work.undo:
    "Undo it."
    kwarg item: String
    no response

schema Todo scope logical:
    item: String key

rule go:
    Todo t
->
    call work.do item: t.item nocooldown
"""


@pytest.fixture(scope="module")
def dialect_name():
    """Register the build_unit dialect, as build-unit does before compiling.

    Through `loader.register_dialect`, not `load_dialect_file` directly: the
    registry is global and registration is not idempotent, so a direct load
    raises `DS_ERR_DIALECT_DUPLICATE_NAME` when an earlier test in the same
    process compiled a build file.
    """
    from build_unit.loader import register_dialect
    if not DIALECT_YAML.is_file():
        pytest.skip(f"no dialect at {DIALECT_YAML}")
    return register_dialect(DIALECT_YAML)


def test_compiles_to_loadable_dsc(dialect_name):
    pyds = pytest.importorskip("pyds")
    out = compile_source(SRC, label="t.build", dialect_name=dialect_name,
                         search_paths=RULES)
    assert out.dsc[:4], "empty dsc"
    with pyds.Engine() as eng:
        eng.load_dsc(out.dsc)
        assert "Todo" in eng.schemas


def test_reports_the_services_the_ruleset_declares(dialect_name):
    """A ServiceDef names its service by its dotted path, so `work.do`
    arrives as one string."""
    out = compile_source(SRC, label="t.build", dialect_name=dialect_name,
                         search_paths=RULES)
    assert {"work.do", "work.undo"} <= out.services, out.services


def test_the_surface_includes_the_services_an_import_declares(dialect_name):
    """A build file declares no services of its own and imports the
    scheduler, so the effects it can `call` are the scheduler's, by their bare
    dotted names, the names a handler binds, not the `scheduler.cache.key`
    qualified form the lowerer also registers."""
    out = compile_source(SRC, label="t.build", dialect_name=dialect_name,
                         search_paths=RULES)
    assert SCHEDULER_SERVICES <= out.services, out.services
    assert not any(s.startswith("scheduler.") for s in out.services), out.services


def test_the_declaration_set_feeds_the_registry_check(dialect_name):
    """End to end: compile the ruleset, bind handlers, verify. One parse
    produces both halves."""
    out = compile_source(SRC, label="t.build", dialect_name=dialect_name,
                         search_paths=RULES)
    reg = Registry()
    for name in out.services:
        reg.handler(name)(lambda session, **kw: None)
    reg.verify(out.services)                       # matches -> silent

    missing = Registry()
    for name in out.services - {"work.undo"}:
        missing.handler(name)(lambda session, **kw: None)
    with pytest.raises(Exception, match="wait forever"):
        missing.verify(out.services)               # work.undo unbound


def test_reports_schemas_too(dialect_name):
    out = compile_source(SRC, label="t.build", dialect_name=dialect_name,
                         search_paths=RULES)
    # The file's own schema by its name, the imported scheduler's by its own
    # name, the library's path and the name ([LIMP.13.1]).
    assert "Todo" in out.schemas
    assert "scheduler.Step" in out.schemas, "the imported scheduler's schemas are missing"
    assert "Step" not in out.schemas, "a library's schema reached the artefact by its bare NAME"


def test_label_is_chosen_not_inherited_from_the_filesystem(dialect_name, tmp_path):
    """The label is an argument, so the same source compiled from two paths
    has the same dsc_hash."""
    a = tmp_path / "one" / "graph.build"
    b = tmp_path / "two" / "graph.build"
    for p in (a, b):
        p.parent.mkdir(parents=True)
        p.write_text(SRC)
    out_a = compile_file(a, dialect_name=dialect_name, label="graph.build",
                         search_paths=RULES)
    out_b = compile_file(b, dialect_name=dialect_name, label="graph.build",
                         search_paths=RULES)
    assert out_a.dsc == out_b.dsc


def test_accepts_one_extension(dialect_name, tmp_path):
    """`.build` and nothing else: any other suffix is an ordinary file,
    refused like any other non-buildfile.
    """
    assert BUILD_SUFFIXES == (".build",)
    p = tmp_path / "g.build"
    p.write_text(SRC)
    assert compile_file(p, dialect_name=dialect_name,
                        search_paths=RULES).services
    for name in ("g.bu", "g.txt"):
        other = tmp_path / name
        other.write_text(SRC)
        with pytest.raises(ValueError, match="not a build file"):
            compile_file(other, dialect_name=dialect_name, search_paths=RULES)
    other = tmp_path / "g.txt"
    other.write_text(SRC)
    with pytest.raises(ValueError, match="not a build file"):
        compile_file(other, dialect_name=dialect_name, search_paths=RULES)


def test_find_build_files_is_sorted_and_ignores_everything_else(tmp_path):
    """Sorted: the generated top-level's content, and so dsc_hash, depends on
    the order.

    `z.bu` sorts last, so a loader that accepted another extension would change
    the tail of this list.
    """
    for name in ("z.bu", "a.build", "m.build", "ignored.md"):
        (tmp_path / name).write_text("")
    assert [p.name for p in find_build_files(tmp_path)] == ["a.build", "m.build"]


def test_a_build_file_that_does_not_compile_reports_its_diagnostics():
    """The error's report is the compiler's diagnostics, with their codes
    and where they are, not a count of them.
    """
    from build_unit.loader import BuildFileError, compile_source
    with pytest.raises(BuildFileError) as caught:
        compile_source("rule broken:\n    NoSuchSchema x\n->\n    emit Nope\n",
                       label="bad.build", dialect_name="build_unit",
                       dialect_file=DIALECT_YAML, search_paths=RULES)
    report = caught.value.report
    assert "DS_VALIDATE" in report, report          # the code
    assert "bad.build" in report or "line" in report  # and where
    assert report.strip() and "compile error(s)" not in report.splitlines()[0]


def test_a_build_file_can_import_another_build_file():
    """A graph that opens with `import wheels` imports `wheels.build`.
    LibraryLoader resolves `<name>.ds` only, so each build file is staged under
    that name.
    """
    import tempfile
    from build_unit.loader import compile_source, libraries
    with tempfile.TemporaryDirectory() as d:
        lib = Path(d) / "wheels.build"
        lib.write_text('rule wheels:\n    Graph\n->\n'
                       '    emit Step   logical id: "w" tool: "sh" argv: "true"\n'
                       '    emit Output logical name: "w" step: "w" pathname: "w"\n')
        assert set(libraries([Path(d)])) == {"wheels"}
        got = compile_source("import wheels\n", label="top.build",
                             dialect_name="build_unit",
                             dialect_file=DIALECT_YAML,
                             search_paths=RULES + [Path(d)])
        assert got.dsc
