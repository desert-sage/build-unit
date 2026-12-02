# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""The compile cache — a warm run loads bytes instead of parsing.

A cached `.dsc` is loaded instead of compiled, and is invalidated by every
compile input: the buildfile, the rules it imports, the label and the
compiler.
"""
import sys
from pathlib import Path

import pytest

pytest.importorskip("pyds")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit import loader                                     # noqa: E402
from build_unit.cli import DIALECT_FILE, RULES_DIR                # noqa: E402
from build_unit.loader import compile_file, compile_key           # noqa: E402

BUILD_DIR = Path(__file__).resolve().parents[1]
RULES = RULES_DIR

GRAPH = """
import scheduler

rule graph:
    Graph
->
    emit Step     logical id: "a.o" tool: "cc" argv: "cc -c a.c"
    emit Output   logical name: "a.o" step: "a.o" pathname: "a.o"
    emit Consumes logical step: "a.o" product: "a.c"
"""


@pytest.fixture
def tree(tmp_path):
    """A build file plus a private copy of the ruleset, so a test can edit the
    scheduler without touching the one the rest of the suite compiles."""
    (tmp_path / "demo.build").write_text(GRAPH)
    rules = tmp_path / "rules"
    rules.mkdir()
    (rules / "scheduler.ds").write_text((RULES / "scheduler.ds").read_text())
    (rules / "partner.ds").write_text((RULES / "partner.ds").read_text())
    return tmp_path


def _compile(tree, cache=True, label="demo.build"):
    return compile_file(tree / "demo.build", dialect_name="build_unit",
                        dialect_file=DIALECT_FILE,
                        search_paths=[tree, tree / "rules"], label=label,
                        cache_dir=(tree / ".build" / "dsc") if cache else None)


def test_a_warm_compile_does_not_reach_the_compiler(tree, monkeypatch):
    """A warm compile does not compile: shown by making a real compile
    impossible, not by timing it."""
    first = _compile(tree)
    monkeypatch.setattr(loader, "compile_source", _boom)
    second = _compile(tree)
    assert second.dsc == first.dsc
    assert second.services == first.services and second.services
    assert second.schemas == first.schemas and second.schemas


def _boom(*a, **kw):
    raise AssertionError("recompiled when the cache should have answered")


def test_editing_the_build_file_misses(tree):
    before = compile_key_of(tree)
    (tree / "demo.build").write_text(GRAPH.replace("cc -c a.c", "cc -O2 -c a.c"))
    assert compile_key_of(tree) != before


def test_editing_the_imported_ruleset_misses(tree):
    """The key covers the rules the build file imports, so a rule change
    misses."""
    before = compile_key_of(tree)
    sched = tree / "rules" / "scheduler.ds"
    sched.write_text(sched.read_text() + "\n# a rule change\n")
    assert compile_key_of(tree) != before


def test_a_different_label_misses(tree):
    """`label` is compiled into the artifact, and dsc_hash covers it, so two
    labels are two entries."""
    assert compile_key_of(tree) != compile_key_of(tree, label="other.build")


def compile_key_of(tree, label="demo.build", compiler_version="0.0.0"):
    return compile_key((tree / "demo.build").read_text(), label=label,
                       dialect_file=DIALECT_FILE,
                       search_paths=[tree, tree / "rules"],
                       compiler_version=compiler_version)


def test_a_different_compiler_misses(tree):
    """The compiler's version is part of the key: `BUILD_UNIT_DSC` can name
    another `dsc` under a fixed source, and a `.dsc` from a `format_major` 4
    compiler is refused by a major-3 runtime with
    `[-502] unsupported format_major`.
    """
    assert compile_key_of(tree) != compile_key_of(tree, compiler_version="9.9.9")


def test_the_compiler_identity_is_not_the_placeholder():
    """The compiler identity is never empty or the placeholder `0.0.0`,
    which every compiler would share.
    """
    from build_unit.loader import compiler_identity
    assert compiler_identity() not in ("", "0.0.0"), compiler_identity()


def test_the_harness_compiles_with_its_own_pyds_dsc_not_the_products(monkeypatch, tmp_path):
    """`DS_MERCURY_DSC` may name a project's compiler in its gates; the
    harness's compiler is the one its own `pyds` carries, which built the libds
    that loads what it compiles. `BUILD_UNIT_DSC` is the harness's own
    override."""
    import pyds
    from build_unit.loader import dsc_path
    bundled = Path(pyds.__file__).resolve().parent / "bin" / "dsc"
    assert bundled.is_file(), "the substrate's pyds carries no dsc"
    monkeypatch.delenv("BUILD_UNIT_DSC", raising=False)
    monkeypatch.setenv("DS_MERCURY_DSC", str(tmp_path / "the-products-dsc"))
    assert dsc_path() == str(bundled)
    monkeypatch.setenv("BUILD_UNIT_DSC", str(tmp_path / "chosen"))
    assert dsc_path() == str(tmp_path / "chosen")


def test_omitting_the_compiler_version_stamps_the_same_artifact_as_passing_it(tree):
    """Two callers, one `.dsc`, whatever either says about the compiler.

    `dsc` stamps its own version, so `compiler_version` keys the cache and does
    not reach the bytes: a record written by one caller is not refused by the
    other with `[-700] FCST dsc_hash does not match the loaded DSC`.
    """
    from build_unit.loader import compiler_identity
    implicit = _compile(tree, cache=False)
    explicit = compile_file(tree / "demo.build", dialect_name="build_unit",
                            dialect_file=DIALECT_FILE,
                            search_paths=[tree, tree / "rules"],
                            label="demo.build",
                            compiler_version=compiler_identity() + "-other")
    assert implicit.dsc == explicit.dsc


def test_a_corrupt_entry_is_a_miss_not_an_error(tree):
    """A corrupt entry is a miss, as in the step index: the build
    recompiles."""
    good = _compile(tree)
    for p in (tree / ".build" / "dsc").glob("*.json"):
        p.write_text("{ not json")
    assert _compile(tree).dsc == good.dsc


def test_a_truncated_dsc_is_a_miss(tree):
    good = _compile(tree)
    for p in (tree / ".build" / "dsc").glob("*.dsc"):
        p.write_bytes(b"")
    assert _compile(tree).dsc == good.dsc


def test_no_cache_dir_means_no_cache(tree):
    """With no cache asked for, nothing is cached and no directory is
    made."""
    assert _compile(tree, cache=False).dsc
    assert not (tree / ".build" / "dsc").exists()


def test_editing_an_imported_build_file_misses(tree):
    """A build file can import another build file (`import pyds` reads
    `pyds.build`), so `*.build` files on the search path are keyed as well as
    `*.ds`."""
    lib = tree / "helper.build"
    lib.write_text("rule helper:\n    Graph g\n->\n    emit Glob logical pattern: \"*.c\"\n")
    before = compile_key_of(tree)
    lib.write_text(lib.read_text().replace("*.c", "*.h"))
    assert compile_key_of(tree) != before
