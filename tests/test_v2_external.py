# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""An `effect: "external"` step is never answered from cache.

The Step schema states it: a step whose result is not a function of its
declared inputs, because it acts on the world, is not answered from cache and
always re-runs; and `--why` says so of every external step. An external step
with inputs is not reused when its inputs have not changed: a board flashed
twice with the same image is flashed twice.

A partner's actions (start a container, stop it) are external steps whose
inputs are the observations before them, so they run on every build, however
alike two runs' readings are.
"""
import shutil
import sys
from pathlib import Path

import pytest

pytest.importorskip("pyds")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit.cli import main                                   # noqa: E402

GRAPH = """
import scheduler

rule graph:
    Graph
->
    emit Step     logical id: "flash" tool: "cp" argv: "cp image.bin board.bin" effect: "external"
    emit Output   logical name: "flash.stamp" step: "flash" pathname: "flash.stamp"
    emit Stamp    logical step: "flash"
    emit Consumes logical step: "flash" product: "image.bin"
"""


def test_an_external_step_runs_again_though_its_inputs_are_unchanged(tmp_path):
    if not shutil.which("cp"):
        pytest.skip("no cp")
    (tmp_path / "flash.build").write_text(GRAPH)
    (tmp_path / "image.bin").write_text("v1\n")
    assert main(["--root", str(tmp_path)]) == 0
    assert (tmp_path / "board.bin").exists()
    (tmp_path / "board.bin").unlink()          # the world moved on since
    assert main(["--root", str(tmp_path)]) == 0
    assert (tmp_path / "board.bin").exists(), (
        "the second build answered the external step from cache: the board was "
        "never flashed, and the build said OK")


def test_an_external_step_is_said_to_be_uncacheable(tmp_path, capsys):
    if not shutil.which("cp"):
        pytest.skip("no cp")
    (tmp_path / "flash.build").write_text(GRAPH)
    (tmp_path / "image.bin").write_text("v1\n")
    assert main(["--root", str(tmp_path)]) == 0
    assert "uncacheable[flash]: effect: external" in capsys.readouterr().err
