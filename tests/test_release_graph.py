# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""release.build compiles and plans every step of a release, so a defect in
it is red here rather than at the release host."""
import sys
from pathlib import Path

import pytest

pytest.importorskip("pyds")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from build_unit.cli import main  # noqa: E402

STEPS = ("suite", "wheel", "wheel-again", "catalogues", "render", "render-again",
         "docs", "docs-again", "reproduced", "manifest")
PARAMS = ["-D", "version=9.9.9", "-D", f"commit={'a' * 40}", "-D", "source_date_epoch=1"]


def test_the_release_graph_plans_every_step(capsys):
    assert main(["--root", str(ROOT), "--dry-run", "release.build", *PARAMS]) == 0
    planned = {line.strip().split(":", 1)[0] for line in capsys.readouterr().out.splitlines()
               if line.startswith("  ")}
    assert set(STEPS) <= planned, sorted(set(STEPS) - planned)


def test_every_step_of_the_release_carries_its_time(capsys):
    assert main(["--root", str(ROOT), "--expand", "release.build"]) == 0
    text = capsys.readouterr().out
    assert "SOURCE_DATE_EPOCH" in text


def test_the_manifest_reads_the_assets_alone():
    text = (ROOT / "release.build").read_text(encoding="utf-8")
    block = text.split("step manifest", 1)[1]
    reads = block.split("reads", 1)[1].split()
    assert reads == ["wheel", "docs"]
