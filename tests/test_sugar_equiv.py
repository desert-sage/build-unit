# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Step sugar: `--compare-graph`.

The comparison says "same" for two buildfiles that describe one graph, and
names exactly what differs for two that do not.
"""
import sys
from pathlib import Path

import pytest

pytest.importorskip("pyds")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit.cli import main                                   # noqa: E402

HAND = """\
rule g:
    Graph
->
    emit Step     logical id: "out.stamp" tool: "true" argv: "true"
    emit Output   logical name: "out.stamp" step: "out.stamp" pathname: "out.stamp"
    emit Stamp    logical step: "out.stamp"
    emit Consumes logical step: "out.stamp" product: "a.c"
    emit Glob     logical pattern: "src/*.c"

rule g_src:
    GlobMatch m where m.pattern == "src/*.c"
->
    emit Consumes logical step: "out.stamp" product: "{m.name}"
"""

SUGAR = """\
step out.stamp
  stamp
  run   true
  reads a.c src/*.c
"""


@pytest.fixture
def tree(tmp_path):
    (tmp_path / "a.c").write_text("int a;\n")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "x.c").write_text("int x;\n")
    (tmp_path / "src" / "y.c").write_text("int y;\n")
    (tmp_path / "old.build").write_text(HAND)
    (tmp_path / "new.build").write_text(SUGAR)
    return tmp_path


def test_a_faithful_port_describes_the_same_graph(tree, capsys):
    assert main(["--root", str(tree), "--compare-graph", "old.build", "new.build"]) == 0
    assert "describe the same graph" in capsys.readouterr().out


def test_a_lost_input_is_named(tree, capsys):
    (tree / "new.build").write_text(SUGAR.replace("reads a.c src/*.c", "reads src/*.c"))
    assert main(["--root", str(tree), "--compare-graph", "old.build", "new.build"]) == 1
    out = capsys.readouterr().out
    # By the schema's own name ([LIMP.13]).
    assert "only in old.build: scheduler.Consumes" in out and "'a.c'" in out, out


def test_a_changed_command_is_a_plan_difference(tree, capsys):
    (tree / "new.build").write_text(SUGAR.replace("run   true", "run   true --x\n  tool  true"))
    assert main(["--root", str(tree), "--compare-graph", "old.build", "new.build"]) == 1
    assert "only in new.build: scheduler.Step" in capsys.readouterr().out


def test_ignore_leaves_a_schema_out(tree, capsys):
    (tree / "old.build").write_text(HAND + """
schema Marker scope logical:
    step: String key

rule marker:
    Graph
->
    emit Marker logical step: "out.stamp"
""")
    assert main(["--root", str(tree), "--compare-graph", "old.build", "new.build"]) == 1
    assert main(["--root", str(tree), "--compare-graph", "old.build", "new.build",
                 "--ignore", "Marker"]) == 0
