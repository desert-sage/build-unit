# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""The carry — an output re-recorded at a new commit, with the proof, instead of
rebuilt.

Every step's key folds the build's revision (`-D commit`), so the record says
which tree each output answers for. The carry keeps the commit in the key and
moves an entry across commits only when:

1. the entry differs from the step's new key ONLY in the revision;
2. the old revision is an ancestor of the new one;
3. the diff between them touches none of the step's leaf inputs and none of the
   build's carry guards (`--carry-guard`: what defines an image, the fleet);
4. the outputs still verify on disk.

Real git, real cc, real files: the property is what the cache and the record
end up holding.
"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pyds = pytest.importorskip("pyds")
if not shutil.which("git") or not shutil.which("cc"):
    pytest.skip("no git or no cc", allow_module_level=True)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit.cli import main                                   # noqa: E402

GRAPH = """
import scheduler

rule graph:
    Graph
->
    emit Step     logical id: "hello.o" tool: "cc" argv: "cc -c -o hello.o hello.c"
    emit Output   logical name: "hello.o" step: "hello.o" pathname: "hello.o"
    emit Consumes logical step: "hello.o" product: "hello.c"

    emit Step     logical id: "hello" tool: "cc" argv: "cc -o hello hello.o"
    emit Output   logical name: "hello" step: "hello" pathname: "hello"
    emit Consumes logical step: "hello" product: "hello.o"
"""

SOURCE = '#include <stdio.h>\nint main(void) { printf("hi\\n"); return 0; }\n'

_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
        "GIT_CONFIG_NOSYSTEM": "1"}


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, env=_ENV).stdout.strip()


def commit(repo: Path, message: str) -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q")
    (r / "demo.build").write_text(GRAPH)
    (r / "hello.c").write_text(SOURCE)
    (r / "README").write_text("one\n")
    (r / "Dockerfile").write_text("FROM scratch\n")
    (r / ".gitignore").write_text(".build/\nhello\nhello.o\n")
    commit(r, "A")
    return r


def build(repo: Path, *extra: str) -> int:
    rev = git(repo, "rev-parse", "HEAD")
    return main(["--root", str(repo), "--revision", "commit",
                 "-D", f"commit={rev}", *extra, "hello"])


def mtimes(repo: Path) -> dict[str, int]:
    return {p: (repo / p).stat().st_mtime_ns for p in ("hello.o", "hello")}


def test_a_commit_that_touches_no_input_carries_every_step(repo, capsys):
    assert build(repo) == 0
    before = mtimes(repo)
    (repo / "README").write_text("two\n")
    commit(repo, "B: an unrelated file")
    capsys.readouterr()
    assert build(repo) == 0
    err = capsys.readouterr().err
    assert mtimes(repo) == before, "a carried step was rebuilt"
    assert "carry[hello.o]" in err and "carry[hello]" in err, err
    assert "start[" not in err, err


def test_the_commit_stays_in_the_key(repo):
    """The key still names the commit, so a carry leaves two entries for
    each step, one per commit, holding the same bytes."""
    assert build(repo) == 0
    (repo / "README").write_text("two\n")
    commit(repo, "B")
    assert build(repo) == 0
    entries = json.loads((repo / ".build" / "cache.json").read_text())["entries"]
    for name in ("hello.o", "hello"):
        keys = [k for k, outs in entries.items()
                if any(o["name"] == name for o in outs)]
        assert len(keys) == 2, (name, keys)
        digests = {o["digest"] for k in keys for o in entries[k] if o["name"] == name}
        assert len(digests) == 1, (name, digests)


def test_the_carry_is_in_the_record(repo):
    assert build(repo) == 0
    a = git(repo, "rev-parse", "HEAD")
    (repo / "README").write_text("two\n")
    b = commit(repo, "B")
    assert build(repo) == 0
    records = sorted((repo / ".build").glob("*.buildstate"))
    data = records[-1].read_bytes()
    assert b"carry" in data and a.encode() in data and b.encode() in data


def test_a_carried_entry_is_reused_at_its_new_commit(repo, capsys):
    """Carried once; after that the entry is the new commit's own."""
    assert build(repo) == 0
    (repo / "README").write_text("two\n")
    commit(repo, "B")
    assert build(repo) == 0
    capsys.readouterr()
    assert build(repo) == 0
    err = capsys.readouterr().err
    assert "reuse[hello.o]" in err and "carry[" not in err, err


def test_an_edited_input_is_not_carried(repo, capsys):
    assert build(repo) == 0
    (repo / "hello.c").write_text(SOURCE.replace("hi", "hello there"))
    commit(repo, "B: the source")
    capsys.readouterr()
    assert build(repo) == 0
    err = capsys.readouterr().err
    assert "start[hello.o]" in err and "carry[hello.o]" not in err, err


def test_a_guarded_path_in_the_diff_forbids_the_carry(repo, capsys):
    """What no key folds — the definition of an image, say — is what the guards
    name. A change to one runs every step, and says which path did it."""
    assert build(repo, "--carry-guard", "Dockerfile") == 0
    (repo / "Dockerfile").write_text("FROM scratch\nLABEL x=y\n")
    commit(repo, "B: the image")
    capsys.readouterr()
    assert build(repo, "--carry-guard", "Dockerfile") == 0
    err = capsys.readouterr().err
    assert "start[hello.o]" in err and "carry[" not in err, err
    line = next(l for l in err.splitlines() if "run[hello.o]" in l)
    assert "Dockerfile" in line, line


def test_an_unrelated_history_is_not_carried(repo, capsys):
    """The entry's commit must be an ancestor: a tree that did not come from it
    has no diff that could prove anything."""
    assert build(repo) == 0
    git(repo, "checkout", "-q", "--orphan", "elsewhere")
    (repo / "README").write_text("elsewhere\n")
    commit(repo, "C: no parent")
    capsys.readouterr()
    assert build(repo) == 0
    err = capsys.readouterr().err
    assert "start[hello.o]" in err and "carry[" not in err, err
    line = next(l for l in err.splitlines() if "run[hello.o]" in l)
    assert "not an ancestor" in line, line


def test_without_a_revision_nothing_carries(repo, capsys):
    """A build that names no revision keys on its `-D` values and rebuilds
    when one moves."""
    a = git(repo, "rev-parse", "HEAD")
    assert main(["--root", str(repo), "-D", f"commit={a}", "hello"]) == 0
    (repo / "README").write_text("two\n")
    b = commit(repo, "B")
    capsys.readouterr()
    assert main(["--root", str(repo), "-D", f"commit={b}", "hello"]) == 0
    err = capsys.readouterr().err
    assert "start[hello.o]" in err and "carry[" not in err, err


def test_why_says_a_step_would_be_carried(repo, capsys):
    assert build(repo) == 0
    (repo / "README").write_text("two\n")
    commit(repo, "B")
    capsys.readouterr()
    assert build(repo, "--why") == 0
    out = capsys.readouterr().out
    assert out.count("carried") == 2, out
    entries = json.loads((repo / ".build" / "cache.json").read_text())["entries"]
    keys = [k for k, outs in entries.items() if any(o["name"] == "hello.o" for o in outs)]
    assert len(keys) == 1, "--why wrote a carried entry into the index"


def test_no_carry_runs_everything_and_still_records_the_revision(repo, capsys):
    """`--no-carry` builds every miss at this revision and carries nothing;
    the revision is recorded all the same, so the next build carries from
    it."""
    assert build(repo) == 0
    (repo / "README").write_text("two\n")
    b = commit(repo, "B")
    capsys.readouterr()
    assert build(repo, "--no-carry") == 0
    err = capsys.readouterr().err
    assert "start[hello.o]" in err and "start[hello]" in err, err
    assert "carry[" not in err, err
    assert "--no-carry" in err, err
    (repo / "README").write_text("three\n")
    commit(repo, "C")
    capsys.readouterr()
    assert build(repo) == 0
    err = capsys.readouterr().err
    assert "carry[hello.o]" in err and f"from {b[:12]}" in err, err
    assert "start[" not in err, err
