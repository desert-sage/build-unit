# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Step sugar through the loader.

The expander refuses what DS cannot see; DS refuses the rest. A DS error in
generated text names the buildfile line, a sugared library is importable, and a
broken sibling nobody imports does not stop an unrelated build.
"""
import sys
from pathlib import Path

import pytest

pytest.importorskip("pyds")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit.cli import DIALECT_FILE, RULES_DIR                # noqa: E402
from build_unit.loader import (BuildFileError, compile_source,    # noqa: E402
                               register_dialect)


@pytest.fixture(scope="module")
def dialect_name():
    return register_dialect(DIALECT_FILE)


def _compile(src, dialect_name, search=(), label="t.build"):
    return compile_source(src, label=label, dialect_name=dialect_name,
                          search_paths=[*search, RULES_DIR])


def test_a_ds_error_in_generated_text_names_the_sugar_line(dialect_name):
    """A slot the schema does not have, read in a generated `argv`: the
    compiler's diagnostic carries a note naming the buildfile line the
    generated text came from. The compiler refuses the unknown slot where it
    is read (DS_VALIDATE_UNKNOWN_SLOT), so the line named is the `run` line
    that reads it. (An unbound name never reaches DS: step sugar refuses it
    first, BU_SUGAR_ROW_UNKNOWN.)"""
    src = ("schema Test scope logical:\n"
           "    name: String key\n"
           "\n"
           "each Test t\n"
           "  step {t.name}\n"
           "    run echo {t.nope}\n")
    with pytest.raises(BuildFileError) as e:
        _compile(src, dialect_name)
    assert "from t.build:6: run echo {t.nope}" in e.value.report, e.value.report


def test_a_ds_error_in_copied_text_names_its_own_line(dialect_name):
    src = ("step a\n"
           "  run true\n"
           "\n"
           "rule r:\n"
           "    Graph\n"
           "->\n"
           '    emit Nope logical x: "1"\n')
    with pytest.raises(BuildFileError) as e:
        _compile(src, dialect_name)
    assert "at t.build:7" in e.value.report, e.value.report


SCHEMAS = ("schema Test scope logical:\n"
           "    name: String key\n"
           "\n")


@pytest.mark.parametrize("body, line, sugar", [
    # an `each`'s `where`: the author's expression, on the `each` line
    ('each Test t where t.nope == "x"\n'
     "  step {t.name}\n"
     "    run true\n", 4, 'each Test t where t.nope == "x"'),
    # a `with`'s `where`, on the `with` line
    ("each Test t\n"
     '  with Test u where u.nope == "x"\n'
     "  step {t.name}\n"
     "    run true\n", 5, 'with Test u where u.nope == "x"'),
    # a `row` into a schema nothing declares, on the `row` line
    ("each Test t\n"
     "  row Nope\n"
     "    name {t.name}\n", 5, "row Nope"),
    # an `extend` reading a slot the row does not have, on the `env` line
    # that reads it
    ("each Test t\n"
     "  extend {t.name}\n"
     "    env X={t.nope}\n", 6, "env X={t.nope}"),
    # DS the author wrote, beside sugar: `at`, on the line of the `emit`
    ('rule r:\n    Graph\n->\n    emit Test logical name: "a" nope: "b"\n'
     "\n"
     "step a\n"
     "  run true\n", 7, None),
])
def test_a_ds_error_names_the_buildfile_line_of_each_form(dialect_name, body, line, sugar):
    """Each expanded node is built at the buildfile line that caused it, so a
    compile diagnostic comes back on the line the author wrote: `from` with
    the sugar for a sugar block, `at` for DS the author wrote."""
    with pytest.raises(BuildFileError) as e:
        _compile(SCHEMAS + body, dialect_name)
    want = f"from t.build:{line}: {sugar}" if sugar else f"at t.build:{line}"
    assert want in e.value.report, e.value.report


def test_a_where_that_is_not_ds_is_a_sugar_error_at_its_line(dialect_name):
    """An author's `where` is parsed as DS; one that does not parse is
    refused at the line and column it was written, before anything compiles."""
    with pytest.raises(BuildFileError) as e:
        _compile(SCHEMAS + "each Test t where t.name ==\n  step {t.name}\n    run true\n",
                 dialect_name)
    assert "BU_SUGAR_PATTERN" in e.value.report and "t.build:4:" in e.value.report, \
        e.value.report


def test_ds_that_does_not_parse_beside_sugar_names_its_line(dialect_name):
    """A file with sugar has its DS parsed; DS that does not parse is
    reported at its own line in the buildfile."""
    src = "step a\n  run true\n\nrule r:\n    Graph\n->\n    emit\n"
    with pytest.raises(BuildFileError) as e:
        _compile(src, dialect_name)
    assert 'File "t.build", line ' in e.value.report, e.value.report
    assert "Traceback" not in e.value.report


@pytest.mark.parametrize("lib, line, note", [
    # DS the library wrote: `at`, on its own line
    ('rule r:\n    Graph\n->\n    emit Nope logical x: "1"\n', 4, "at lib.build:4"),
    # a library's sugar: `from`, with the sugar line
    ("schema Test scope logical:\n    name: String key\n\n"
     "each Test t\n  step {t.name}\n    run echo {t.nope}\n", 6,
     "from lib.build:6: run echo {t.nope}"),
])
def test_a_ds_error_in_a_library_names_the_librarys_line(tmp_path, dialect_name,
                                                          lib, line, note):
    """A buildfile library is staged as a module of its own, written by
    `unparse`: a diagnostic in it comes back on the library's buildfile
    line through that module's line map, as the program's does."""
    (tmp_path / "lib.build").write_text(lib)
    with pytest.raises(BuildFileError) as e:
        _compile("import lib\n", dialect_name, search=[tmp_path])
    assert note in e.value.report, e.value.report


def test_a_sugar_error_is_a_build_file_error(dialect_name):
    with pytest.raises(BuildFileError) as e:
        _compile("step a\n  frobnicate\n", dialect_name)
    assert "BU_SUGAR_KEYWORD" in e.value.report


def test_a_sugared_library_is_importable(tmp_path, dialect_name):
    (tmp_path / "lib.build").write_text("step lib.stamp\n  stamp\n  run true\n")
    assert _compile("import lib\n", dialect_name, search=[tmp_path]).dsc


def test_a_broken_sibling_nobody_imports_does_not_stop_a_build(tmp_path, dialect_name):
    (tmp_path / "bad.build").write_text("step x\n  frobnicate\n")
    assert _compile("step a\n  run true\n", dialect_name, search=[tmp_path]).dsc
    with pytest.raises(BuildFileError) as e:
        _compile("import bad\n", dialect_name, search=[tmp_path])
    assert "bad.build" in e.value.report and "BU_SUGAR_" in e.value.report


def test_a_param_declared_differently_in_an_imported_file_is_refused(tmp_path, dialect_name):
    (tmp_path / "lib.build").write_text("param cc = gcc\n\nstep lib.o\n  run {cc} x\n")
    top = "import lib\n\nparam cc = clang\n\nstep top.o\n  run {cc} y\n"
    with pytest.raises(BuildFileError) as e:
        _compile(top, dialect_name, search=[tmp_path])
    assert "BU_SUGAR_PARAM_CONFLICT" in e.value.report and "lib.build" in e.value.report
    # the same default in both is not a conflict
    assert _compile(top.replace("clang", "gcc"), dialect_name, search=[tmp_path]).dsc
