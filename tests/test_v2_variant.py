# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""The per-configuration output overlay.

A step key folds argv, tool, inputs, toolchain and declared outputs, but an
output's path is written by the graph, so two configurations of one graph write
the same file. A graph that opts in writes each configured build's outputs under
a directory of its own: a variant build does not touch the default artifact, and
a default build gains no directory.
"""
import shutil
import sys
from pathlib import Path

import pytest

pyds = pytest.importorskip("pyds")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit.cli import DIALECT_FILE, RULES_DIR, main                                   # noqa: E402
from build_unit.effects import (VARIANT_DIR, relocated,           # noqa: E402
                                resolve, variant_tag)

BUILD_DIR = Path(__file__).resolve().parents[1]

# A recipe that addresses its output through the `{outputs}` token rather than
# spelling the path, so relocation takes effect. `cp` copies its input to the
# destination.
#
# Written `{{outputs}}`, as a fan-in writes `{{objs}}`: a single brace is DS
# interpolation and wants a binding of that name, so the compiled argv carries
# a literal `{outputs}` for the harness to substitute.
GRAPH = """
import scheduler

rule graph:
    Graph
->
    emit Isolated logical id: "graph"
    emit Step     logical id: "out.txt" tool: "cp" argv: "cp src.txt {{outputs}}"
    emit Output   logical name: "out.txt" step: "out.txt" pathname: "out.txt"
    emit Consumes logical step: "out.txt" product: "src.txt"
"""

# The same graph without the opt-in, spelling its output path.
UNMIGRATED = GRAPH.replace('    emit Isolated logical id: "graph"\n', "") \
                  .replace("{{outputs}}", "out.txt")


@pytest.fixture
def tree(tmp_path):
    if not shutil.which("cp"):
        pytest.skip("no cp")
    (tmp_path / "demo.build").write_text(GRAPH)
    (tmp_path / "src.txt").write_text("content\n")
    return tmp_path


# ── the tag ─────────────────────────────────────────────────────────────────

def test_no_parameters_means_no_tag():
    """No parameters, no tag, no overlay: a build with no `-D` writes at
    its declared paths."""
    assert variant_tag({}) == ""
    assert relocated("libds.a", "") == "libds.a"


def test_the_tag_does_not_depend_on_the_order_they_were_typed():
    a = variant_tag({"cc": "clang", "opt": "-O2"})
    b = variant_tag({"opt": "-O2", "cc": "clang"})
    assert a == b != ""


def test_different_configurations_get_different_tags():
    assert variant_tag({"cflags": "--coverage"}) != variant_tag({"cflags": "-fsanitize=address"})


def test_a_tag_relocates_under_the_state_directory():
    """The overlay is under `.build/`, beside the record and the index."""
    assert relocated("libds.a", "abc123") == f"{VARIANT_DIR}/abc123/libds.a"


# ── reads fall through, writes land in the overlay ──────────────────────────

def test_a_leaf_resolves_through_the_overlay_first(tmp_path):
    """A leaf the variant built in an earlier run resolves to the
    variant's copy, so one run can build an archive and the next link against
    it."""
    (tmp_path / "libds.a").write_text("pristine")
    over = tmp_path / VARIANT_DIR / "tag1"
    over.mkdir(parents=True)
    (over / "libds.a").write_text("instrumented")
    assert resolve("libds.a", tmp_path, "tag1").read_text() == "instrumented"
    assert resolve("libds.a", tmp_path, "").read_text() == "pristine"


def test_a_source_the_variant_has_not_produced_falls_through(tmp_path):
    """A file the variant has not built, such as every source file,
    resolves in the base tree."""
    (tmp_path / "main.c").write_text("int main(void){return 0;}")
    (tmp_path / VARIANT_DIR / "tag1").mkdir(parents=True)
    assert resolve("main.c", tmp_path, "tag1") == tmp_path / "main.c"


# ── end to end ──────────────────────────────────────────────────────────────

def test_a_default_build_gains_no_overlay(tree):
    assert main(["--root", str(tree), "out.txt"]) == 0
    assert (tree / "out.txt").read_text() == "content\n"
    assert not (tree / VARIANT_DIR).exists()


def test_a_variant_build_writes_into_its_overlay(tree):
    assert main(["--root", str(tree), "-D", "mode=asan", "out.txt"]) == 0
    tag = variant_tag({"mode": "asan"})
    assert (tree / VARIANT_DIR / tag / "out.txt").read_text() == "content\n"


def test_a_variant_build_does_not_touch_the_default_artifact(tree):
    """A configured build leaves the default build's output untouched."""
    assert main(["--root", str(tree), "out.txt"]) == 0
    before = (tree / "out.txt").stat().st_mtime_ns
    (tree / "src.txt").write_text("EDITED\n")
    assert main(["--root", str(tree), "-D", "mode=asan", "out.txt"]) == 0

    assert (tree / "out.txt").stat().st_mtime_ns == before
    assert (tree / "out.txt").read_text() == "content\n"
    tag = variant_tag({"mode": "asan"})
    assert (tree / VARIANT_DIR / tag / "out.txt").read_text() == "EDITED\n"


def test_a_graph_that_ignores_the_parameter_still_relocates(tree):
    """This graph never reads `mode`, and its output still moves: any
    configured build is a different build, whichever steps its parameters
    reach."""
    assert "mode" not in (tree / "demo.build").read_text()
    assert main(["--root", str(tree), "-D", "mode=asan", "out.txt"]) == 0
    assert (tree / VARIANT_DIR / variant_tag({"mode": "asan"}) / "out.txt").is_file()


def test_two_variants_do_not_collide(tree):
    for mode, body in (("asan", "A\n"), ("cov", "B\n")):
        (tree / "src.txt").write_text(body)
        assert main(["--root", str(tree), "-D", f"mode={mode}", "out.txt"]) == 0
    assert (tree / VARIANT_DIR / variant_tag({"mode": "asan"}) / "out.txt").read_text() == "A\n"
    assert (tree / VARIANT_DIR / variant_tag({"mode": "cov"}) / "out.txt").read_text() == "B\n"


def test_the_variant_rides_in_the_step_key(tree):
    """Two configurations of one step have two keys, so one's cache entry
    does not answer the other's lookup."""
    assert main(["--root", str(tree), "-D", "mode=asan", "out.txt"]) == 0
    assert main(["--root", str(tree), "-D", "mode=cov", "out.txt"]) == 0
    from build_unit.cache import Cache
    index = Cache.load(tree / ".build" / "cache.json")
    assert len(index) >= 2, "two configurations shared one key"


def test_the_record_carries_the_tag(tree):
    """The record holds the `Variant` fact with its tag, beside the
    `Parameter` facts that produced it."""
    import json
    verdict = tree / "v.json"
    assert main(["--root", str(tree), "-D", "mode=asan", "--verdict",
                 str(verdict), "out.txt"]) == 0
    from build_unit.loader import compile_file
    from build_unit.record import latest, replay
    dsc = compile_file(tree / "demo.build", dialect_name="build_unit",
                       label="demo.build",
                       search_paths=[tree, RULES_DIR]).dsc
    tape = replay(latest(tree / ".build", "demo.build"), dsc)
    v = tape["Variant"].one(id="variant")
    assert v is not None and v.slots["tag"] == variant_tag({"mode": "asan"})
    assert json.loads(verdict.read_text())["ok"]


def test_the_harness_creates_the_directory_it_asked_for(tree):
    """The harness creates the overlay directory before the step runs; a
    recipe does not create the directory it writes into."""
    tag = variant_tag({"mode": "asan"})
    assert not (tree / VARIANT_DIR / tag).exists()
    assert main(["--root", str(tree), "-D", "mode=asan", "out.txt"]) == 0
    assert (tree / VARIANT_DIR / tag / "out.txt").is_file()


def test_a_graph_that_has_not_opted_in_does_not_relocate(tmp_path):
    """A graph that has not opted in writes at its declared paths, even
    under `-D`."""
    if not shutil.which("cp"):
        pytest.skip("no cp")
    (tmp_path / "demo.build").write_text(UNMIGRATED)
    (tmp_path / "src.txt").write_text("content\n")
    assert main(["--root", str(tmp_path), "-D", "mode=asan", "out.txt"]) == 0
    assert (tmp_path / "out.txt").read_text() == "content\n"
    assert not (tmp_path / VARIANT_DIR).exists()


def test_an_output_that_climbs_out_of_the_root_is_refused(tmp_path):
    """`../../examples/integration/harness` under the overlay normalises to
    the same path for every tag, so an output that climbs out of the root is
    refused."""
    from build_unit.effects import escapes
    assert escapes("../../examples/integration/harness")
    assert not escapes("dsc/loader.o")
    with pytest.raises(ValueError, match="climbs out of the build root"):
        relocated("../../examples/x", "tag1")
