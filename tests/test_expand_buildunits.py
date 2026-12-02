# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""`buildunit` / `imports` — the scope, and the four ways to escape it.

A `buildunit` is a named scope for the params and tables written inside it.
Each test here is one way a name could escape its scope, and does not:

  1. a buildunit's param does not reach the file's `-D` surface, or the reverse
  2. two buildunits may declare one schema name
  3. step ids are not scoped: they stay global
  4. an unbound required param is refused rather than defaulted

A buildfile with no buildunit expands as itself (`test_expand_scan`).
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit.expand import SugarError, expand                    # noqa: E402


def codes(src: str) -> list[str]:
    with pytest.raises(SugarError) as e:
        expand(src, label="u.build")
    return [d.code for d in e.value.diags]


WHEEL = """\
param version = 0.0.0

buildunit pyds_wheel
  param version
  param cflags_extra = ""
  step pyds-linux-amd64
    run python3 -m build --wheel {version} {cflags_extra}

imports
  pyds_wheel
    version {version}
"""


def test_the_whole_chain_from_a_bare_D_to_a_scoped_read():
    """`-D version` reaches a buildunit's `version` WITHOUT naming a scoped key.

    End to end, so a caller's `-D` needs no edit when a file moves its knobs
    into a buildunit:

        -D version  ->  Cfg version                    (the file's own surface)
                    ->  ParamDefault pyds_wheel.version (the binding, below)
                    ->  Cfg pyds_wheel.version          (the scheduler resolves it)
                    ->  the step reads it

    The binding rule is gated on `Cfg version`, so the scoped default exists
    only when the file's own parameter does.
    """
    text = expand(WHEEL, label="u.build").text

    # the file's own param is NOT mangled: it is the CLI surface
    assert 'emit ParamDefault logical name: "version" val: "0.0.0"' in text
    # a buildunit param WITH a default emits its own, mangled
    assert 'emit ParamDefault logical name: "pyds_wheel.cflags_extra"' in text
    # the required one emits NO default of its own — the binding is its only fact
    assert text.count('name: "pyds_wheel.version"') == 1
    # and that one fact is the binding, carrying the importer's value
    assert ('emit ParamDefault logical name: "pyds_wheel.version" '
            'val: "{bu_version.val}"') in text
    assert 'Cfg bu_version where bu_version.name == "version"' in text
    # the step reads the SCOPED key through a scoped binding
    assert ('Cfg bu_pyds_wheel__version where '
            'bu_pyds_wheel__version.name == "pyds_wheel.version"') in text


def test_a_buildunit_may_not_read_the_files_own_params():
    """The interface is closed, so the header is the whole of it: `{version}`
    does not fall through to a top-level param, around the binding the
    importer supplies.
    """
    assert codes("param version = 1\n\n"
                 "buildunit w\n"
                 "  step s\n"
                 "    run make {version}\n") == ["BUILDUNIT_UNDECLARED"]


def test_a_buildunits_param_does_not_leak_to_the_file():
    """The other direction: a file-scope block cannot read a buildunit's param.

    `{jar}` at file scope is an ORDINARY undeclared parameter — a
    required `Parameter`, not the buildunit's `Cfg`. If the scope leaked, the
    two would be one name and `-D jar` would reach inside.
    """
    text = expand("buildunit w\n"
                  "  param jar = /opt/a.jar\n"
                  "  step a\n"
                  "    run run-a {jar}\n"
                  "\n"
                  "step b\n"
                  "  run run-b {jar}\n", label="u.build").text
    assert 'Cfg bu_w__jar where bu_w__jar.name == "w.jar"' in text
    assert 'Parameter bu_jar where bu_jar.name == "jar"' in text


def test_two_buildunits_may_declare_one_schema_name():
    """A schema declared in a buildunit is scoped to it.

    Two test graphs that both declare `table Test`, with different columns,
    share a file, each in its own buildunit.
    """
    text = expand("buildunit impl\n"
                  "  table Test\n"
                  "    name  vg\n"
                  "    a     yes\n"
                  "  each Test t\n"
                  "    step {t.name}.impl\n"
                  "      run ./{t.name}\n"
                  "\n"
                  "buildunit spec\n"
                  "  table Test\n"
                  "    name\n"
                  "    b\n"
                  "  each Test t\n"
                  "    step {t.name}.spec\n"
                  "      run ./{t.name}\n", label="u.build").text
    assert "schema impl__Test scope logical:" in text
    assert "schema spec__Test scope logical:" in text
    # each `each` patterns over ITS OWN schema, not the other's
    assert "    impl__Test t\n" in text
    assert "    spec__Test t\n" in text


def test_a_buildunit_still_patterns_over_a_global_schema():
    """Scoping a schema name must not hide the ones a buildunit does not own.

    `Step`, `GlobMatch` and the scheduler's vocabulary are global, and a
    buildunit that could not name them could not `extend every step`.
    """
    text = expand("buildunit w\n"
                  "  extend every step\n"
                  "    env K=v\n", label="u.build").text
    assert "    Step bu_s\n" in text


def test_step_ids_are_not_scoped():
    """Step ids are global: a step id is the target a user names, so two
    buildunits declaring one step id collide as two blocks in one file do.
    """
    assert codes("buildunit a\n"
                 "  step s\n"
                 "    run x\n"
                 "\n"
                 "buildunit b\n"
                 "  step s\n"
                 "    run y\n") == ["DUPLICATE_STEP"]


def test_an_unbound_required_parameter_is_refused():
    """No fall-through to a top-level `-D`."""
    assert codes("param version = 1\n\n"
                 "buildunit w\n"
                 "  param version\n"
                 "  step s\n"
                 "    run make {version}\n"
                 "\n"
                 "imports\n"
                 "  w\n") == ["BUILDUNIT_UNBOUND"]


def test_a_param_with_a_default_need_not_be_bound():
    """Only the REQUIRED ones are required — a default is a default."""
    text = expand("buildunit w\n"
                  "  param jar = /opt/a.jar\n"
                  "  step s\n"
                  "    run run {jar}\n"
                  "\n"
                  "imports\n"
                  "  w\n", label="u.build").text
    assert 'emit ParamDefault logical name: "w.jar" val: "/opt/a.jar"' in text


def test_buildunits_do_not_nest():
    """Flat: a scoped name is a pair, never a path."""
    assert codes("buildunit a\n"
                 "  buildunit b\n"
                 "    step s\n"
                 "      run x\n") == ["NESTED"]


def test_a_buildunit_is_imported_once_not_instantiated():
    """Step ids are global, so a second import emits them twice."""
    assert codes("buildunit w\n"
                 "  param v\n"
                 "  step s\n"
                 "    run make {v}\n"
                 "\n"
                 "imports\n"
                 "  w\n"
                 "    v 1\n"
                 "  w\n"
                 "    v 2\n") == ["BUILDUNIT_DUPLICATE"]


def test_importing_or_binding_something_undeclared_is_refused():
    assert codes("imports\n  nope\n") == ["BUILDUNIT_UNKNOWN"]
    assert codes("buildunit w\n"
                 "  param a\n"
                 "  step s\n"
                 "    run make {a}\n"
                 "\n"
                 "imports\n"
                 "  w\n"
                 "    a 1\n"
                 "    b 2\n") == ["BUILDUNIT_UNKNOWN"]


def test_two_buildunits_may_each_declare_the_same_param_name():
    """Two buildunits may each declare `cc`.

    Two files may not: `ParamDefault` is keyed by name, so the loader refuses
    `param cc = gcc` in one file against `param cc = cc` in another it imports
    as BU_SUGAR_PARAM_CONFLICT.
    """
    text = expand("buildunit lib\n"
                  "  param cc = gcc\n"
                  "  step o\n"
                  "    run {cc} -c\n"
                  "\n"
                  "buildunit tests\n"
                  "  param cc = cc\n"
                  "  step t\n"
                  "    run {cc} -o t\n", label="u.build").text
    assert 'name: "lib.cc" val: "gcc"' in text
    assert 'name: "tests.cc" val: "cc"' in text
