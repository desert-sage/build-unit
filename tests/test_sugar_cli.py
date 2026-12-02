# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Step sugar at the command line: `--expand`, the record,
and the compile cache key."""
import hashlib
import sys
from pathlib import Path

import pytest

pytest.importorskip("pyds")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit import expand as sugar                            # noqa: E402
from build_unit.cli import DIALECT_FILE, RULES_DIR, main          # noqa: E402
from build_unit.loader import compile_key, compile_source, register_dialect  # noqa: E402
from build_unit.record import latest, replay                      # noqa: E402

SUGAR = "step ok.stamp\n  stamp\n  run true\n"
HAND = """\
rule g:
    Graph
->
    emit Step   logical id: "ok.stamp" tool: "true" argv: "true"
    emit Output logical name: "ok.stamp" step: "ok.stamp" pathname: "ok.stamp"
    emit Stamp  logical step: "ok.stamp"
"""


def test_expand_prints_the_expansion(tmp_path, capsys):
    (tmp_path / "s.build").write_text(SUGAR)
    assert main(["--root", str(tmp_path), "--expand", "s.build"]) == 0
    assert capsys.readouterr().out == sugar.expand(SUGAR, label="s.build").text


def test_expand_reports_sugar_errors_and_fails(tmp_path, capsys):
    (tmp_path / "s.build").write_text("step a\n  frobnicate\n")
    assert main(["--root", str(tmp_path), "--expand", "s.build"]) == 1
    assert "BU_SUGAR_" in capsys.readouterr().err


def test_expand_takes_several_files(tmp_path, capsys):
    (tmp_path / "a.build").write_text(SUGAR)
    (tmp_path / "b.build").write_text(HAND)
    assert main(["--root", str(tmp_path), "--expand", "a.build", "b.build"]) == 0
    out = capsys.readouterr().out
    assert "# ==== a.build ====" in out and "# ==== b.build ====" in out


def _provenance(root, name):
    dsc = compile_source((root / name).read_text(), label=name,
                         dialect_name=register_dialect(DIALECT_FILE),
                         search_paths=[root, RULES_DIR]).dsc
    tape = replay(latest(root / ".build", name), dsc)
    return {f.slots["attr"]: f.slots["val"]
            for f in tape["Provenance"] if f.slots.get("kind") == "source"}


def test_a_sugared_build_records_what_it_was_expanded_from(tmp_path):
    (tmp_path / "s.build").write_text(SUGAR)
    assert main(["--root", str(tmp_path), "ok.stamp"]) == 0
    assert _provenance(tmp_path, "s.build") == {
        "sha256": hashlib.sha256(SUGAR.encode()).hexdigest(),
        "expander": sugar.VERSION,
    }


def test_a_build_without_sugar_records_nothing_new(tmp_path):
    (tmp_path / "h.build").write_text(HAND)
    assert main(["--root", str(tmp_path), "ok.stamp"]) == 0
    assert _provenance(tmp_path, "h.build") == {}


def test_the_compile_key_moves_with_the_expander(monkeypatch):
    kw = dict(label="t.build", dialect_file=None, search_paths=None,
              compiler_version="x")
    before = compile_key(SUGAR, **kw)
    monkeypatch.setattr(sugar, "VERSION", sugar.VERSION + "-next")
    assert compile_key(SUGAR, **kw) != before
