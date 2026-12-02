# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Local slots and the ref view, end to end.

A build reads everything from the committed ref, local steps run in
independent slot clones beside the checkout, and a slot is synced to the
committed ref. A real git repository, a real build.ini and real `cp` steps; the
tests read what git and the filesystem end up holding.
"""
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pyds = pytest.importorskip("pyds")
if not shutil.which("git"):
    pytest.skip("no git", allow_module_level=True)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit.cli import main                                   # noqa: E402

GRAPH = """
import scheduler

rule graph:
    Graph
->
    emit Step     logical id: "copy" tool: "cp" argv: "cp in.txt out.txt"
    emit Output   logical name: "out.txt" step: "copy" pathname: "out.txt"
    emit Consumes logical step: "copy" product: "in.txt"

    emit Step     logical id: "again" tool: "cp" argv: "cp out.txt again.txt"
    emit Output   logical name: "again.txt" step: "again" pathname: "again.txt"
    emit Consumes logical step: "again" product: "out.txt"

    emit Step     logical id: "extra" tool: "cp" argv: "cp extra.txt extra-out.txt"
    emit Output   logical name: "extra-out.txt" step: "extra" pathname: "extra-out.txt"
    emit Consumes logical step: "extra" product: "extra.txt"
"""

INI = "[repo]\nrev = git -C {root} rev-parse HEAD\n"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "checkout"
    r.mkdir()
    _git(r, "init", "-q")
    _git(r, "config", "user.email", "t@example.com")
    _git(r, "config", "user.name", "t")
    (r / "demo.build").write_text(GRAPH)
    (r / "build.ini").write_text(INI)
    (r / "in.txt").write_text("committed\n")
    (r / ".gitignore").write_text(".build/\nout.txt\nagain.txt\nextra*.txt\n")
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "fixture")
    # `extra.txt` is committed here and taken back out of the ref by the one
    # test about that, so every other test builds a graph that resolves: an
    # untracked file does not resolve.
    (r / "extra.txt").write_text("untracked\n")
    _git(r, "add", "-f", "extra.txt")
    _git(r, "commit", "-q", "-m", "extra")
    return r


def _build(repo: Path, monkeypatch) -> int:
    monkeypatch.setenv("BUILD_INI", str(repo / "build.ini"))
    monkeypatch.chdir(repo)
    return main(["--root", str(repo), "demo.build"])


def test_an_uncommitted_edit_does_not_reach_the_build(repo, monkeypatch):
    """A build reads everything from the ref. The edit is in the checkout and
    the build copies what was committed."""
    (repo / "in.txt").write_text("edited, not committed\n")
    assert _build(repo, monkeypatch) == 0
    assert (repo / "out.txt").read_text() == "committed\n"
    assert (repo / "again.txt").read_text() == "committed\n"


def test_the_trees_live_beside_the_checkout(repo, monkeypatch):
    """The ref view and the slot are clones beside the checkout, and the
    outputs come back to the checkout."""
    assert _build(repo, monkeypatch) == 0
    beside = Path(f"{repo}.slots")
    assert (beside / "ref" / ".git").exists()
    assert (beside / "1" / ".git").exists()
    assert not (repo / ".slots").exists()
    assert (repo / "out.txt").is_file()


def test_a_slot_is_an_independent_clone(repo, monkeypatch):
    """A slot is independent: `--no-hardlinks` means no object file is
    shared with the checkout."""
    assert _build(repo, monkeypatch) == 0
    slot = Path(f"{repo}.slots") / "1"
    alternates = slot / ".git" / "objects" / "info" / "alternates"
    assert not alternates.exists()
    theirs = {p.stat().st_ino for p in (repo / ".git" / "objects").rglob("*") if p.is_file()}
    ours = {p.stat().st_ino for p in (slot / ".git" / "objects").rglob("*") if p.is_file()}
    assert not theirs & ours


def test_an_untracked_input_is_refused(repo, monkeypatch, capsys):
    """A build's inputs come from the ref and its outputs from the graph,
    never from what an earlier invocation left in the tree.

    `extra.txt` stays on disk and leaves the ref, as an earlier invocation's
    output does: present, readable, and in no commit. It is unsatisfiable, and
    the step that consumes it does not run. The fixture's other tests build the
    same graph with the file committed."""
    _git(repo, "rm", "-q", "--cached", "extra.txt")
    _git(repo, "commit", "-q", "-m", "untrack extra.txt")
    assert _build(repo, monkeypatch) != 0
    assert not (repo / "extra-out.txt").exists()
    err = capsys.readouterr().err
    assert "extra.txt is in this checkout but not in the ref" in err, err


def test_an_unpushed_commit_builds(repo, monkeypatch):
    """Slots sync from the checkout itself, not from a remote, so a commit that
    exists only here builds exactly as a pushed one would."""
    (repo / "in.txt").write_text("second commit\n")
    _git(repo, "commit", "-q", "-am", "local only")
    assert _build(repo, monkeypatch) == 0
    assert (repo / "out.txt").read_text() == "second commit\n"


def test_a_dry_run_plans_the_committed_graph(repo, monkeypatch, capsys):
    """A dry run is a build's plan, so it reads the ref the build would read: an
    uncommitted edit to the buildfile does not reach the printed commands."""
    build = repo / "demo.build"
    build.write_text(build.read_text().replace("cp in.txt out.txt",
                                                "cp in.txt edited.txt"))
    monkeypatch.setenv("BUILD_INI", str(repo / "build.ini"))
    monkeypatch.chdir(repo)
    assert main(["--root", str(repo), "--dry-run", "demo.build"]) == 0
    out = capsys.readouterr().out
    assert "cp in.txt out.txt" in out
    assert "edited.txt" not in out
