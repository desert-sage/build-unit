# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""`--protect GLOB` — an output that may be reused or carried, never rebuilt.

A protected step that would run fails without running, and the build
dispatches nothing after it. A build resumed after a fix stops before it
rebuilds a protected artifact.
"""
import shutil
import sys
from pathlib import Path

import pytest

pyds = pytest.importorskip("pyds")
if not shutil.which("cc"):
    pytest.skip("no cc", allow_module_level=True)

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


@pytest.fixture
def tree(tmp_path):
    (tmp_path / "demo.build").write_text(GRAPH)
    (tmp_path / "hello.c").write_text(SOURCE)
    return tmp_path


def test_a_protected_step_that_would_run_is_refused(tree, capsys):
    rc = main(["--root", str(tree), "--protect", "hello", "hello"])
    err = capsys.readouterr().err
    assert rc == 1, err
    assert "REFUSED[hello]" in err and "--protect" in err, err
    assert (tree / "hello.o").is_file(), "an unprotected step was not allowed to run"
    assert not (tree / "hello").exists(), "the protected step ran"


def test_a_protected_step_that_is_reused_passes(tree, capsys):
    """A protected step that is reused passes: protection forbids a rebuild,
    not the artifact."""
    assert main(["--root", str(tree), "hello"]) == 0
    capsys.readouterr()
    assert main(["--root", str(tree), "--protect", "hello", "hello"]) == 0


INDEPENDENT = """
import scheduler

rule graph:
    Graph
->
    emit Step     logical id: "gen" tool: "cp" argv: "cp other.c copy.c"
    emit Output   logical name: "copy.c" step: "gen" pathname: "copy.c"
    emit Consumes logical step: "gen" product: "other.c"

    emit Step     logical id: "hello.o" tool: "cc" argv: "cc -c -o hello.o hello.c"
    emit Output   logical name: "hello.o" step: "hello.o" pathname: "hello.o"
    emit Consumes logical step: "hello.o" product: "hello.c"

    emit Step     logical id: "other.o" tool: "cc" argv: "cc -c -o other.o copy.c"
    emit Output   logical name: "other.o" step: "other.o" pathname: "other.o"
    emit Consumes logical step: "other.o" product: "copy.c"

    emit Step     logical id: "all" tool: "cc" argv: "cc -o all hello.o other.o"
    emit Output   logical name: "all" step: "all" pathname: "all"
    emit Consumes logical step: "all" product: "hello.o"
    emit Consumes logical step: "all" product: "other.o"
"""


def test_the_build_dispatches_nothing_after_a_refusal(tmp_path, capsys):
    """After a refusal no step is dispatched: `other.o` depends on nothing
    `hello.o` makes, becomes ready a round after the refusal, and does not
    start."""
    (tmp_path / "demo.build").write_text(INDEPENDENT)
    (tmp_path / "hello.c").write_text(SOURCE)
    (tmp_path / "other.c").write_text("int other(void) { return 1; }\n")
    rc = main(["--root", str(tmp_path), "--protect", "hello.o", "all"])
    err = capsys.readouterr().err
    assert rc == 1, err
    assert "REFUSED[hello.o]" in err, err
    assert "start[other.o]" not in err, err
    assert not (tmp_path / "other.o").exists(), "a step started after the refusal"


def test_a_glob_protects_every_match(tree, capsys):
    rc = main(["--root", str(tree), "--protect", "hel*", "hello"])
    err = capsys.readouterr().err
    assert rc == 1 and "REFUSED[hello.o]" in err, err
    assert not (tree / "hello.o").exists()
