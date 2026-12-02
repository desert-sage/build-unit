# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Named source roots: a graph, its steps' scripts and their reads from
a tooling checkout beside the build root.

A project may keep its tooling in a checkout of its own while the sources a
step compiles, the buildfiles and every output stay in the main tree. A build
then reads from two trees, and these are the properties asked of the second: a graph in it builds a target in the build root; a file in
it is a leaf by its symbolic name whose digest is the file's; an uncommitted
one does not resolve in a deployment; a carry never crosses a change to one;
both refs are in the record; and a placed step reads the host's copy, mounted
read-only in a container.

Real files, real git, real `cp` steps, as test_slots.py and test_carry.py.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pyds = pytest.importorskip("pyds")
if not shutil.which("git"):
    pytest.skip("no git", allow_module_level=True)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit import effects, named_roots, remote                # noqa: E402
from build_unit.cli import RULES_DIR, main                         # noqa: E402
from build_unit.expand import expand                               # noqa: E402

# The graph lives in the tooling root. Its first step reads a file of the root
# by name and runs it from `{root:tools}`; its second reads the build root; its
# import is the build root's own buildfile.
CI = """
import scheduler
import shared

rule graph:
    Graph
->
    emit Step     logical id: "copy" tool: "cp" argv: "cp {{root:tools}}/data.txt out.txt"
    emit Output   logical name: "out.txt" step: "copy" pathname: "out.txt"
    emit Consumes logical step: "copy" product: "@tools/data.txt"

    emit Step     logical id: "local" tool: "cp" argv: "cp in.txt local.txt"
    emit Output   logical name: "local.txt" step: "local" pathname: "local.txt"
    emit Consumes logical step: "local" product: "in.txt"
"""

SHARED = """
import scheduler

rule shared:
    Graph
->
    emit Step     logical id: "shared" tool: "cp" argv: "cp in.txt shared.txt"
    emit Output   logical name: "shared.txt" step: "shared" pathname: "shared.txt"
    emit Consumes logical step: "shared" product: "in.txt"
"""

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


def _trees(tmp_path: Path, monkeypatch, ini: str, *, with_git: bool):
    build, tools = tmp_path / "build", tmp_path / "tools"
    build.mkdir()
    tools.mkdir()
    (build / "build.ini").write_text(ini)
    (build / "in.txt").write_text("from the build root\n")
    (build / "shared.build").write_text(SHARED)
    (tools / "ci.build").write_text(CI)
    (tools / "data.txt").write_text("from the tooling root\n")
    if with_git:
        (build / ".gitignore").write_text(".build/\n*.txt\n!in.txt\n")
        for r in (build, tools):
            git(r, "init", "-q")
            commit(r, "fixture")
    monkeypatch.setenv("BUILD_INI", str(build / "build.ini"))
    monkeypatch.chdir(build)
    return build, tools


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    """No git anywhere: both roots are read in place."""
    return _trees(tmp_path, monkeypatch, "[roots]\ntools = ../tools\n", with_git=False)


@pytest.fixture
def deployed(tmp_path, monkeypatch):
    """A deployment: the build root reads its committed ref, and so does the
    tooling root."""
    return _trees(tmp_path, monkeypatch,
                  "[repo]\nrev = git -C {root} rev-parse HEAD\n\n[roots]\ntools = ../tools\n",
                  with_git=True)


def _keys(build: Path, tools: Path) -> dict[str, str]:
    """The step keys of the latest run of `@tools/ci.build`, from its record."""
    from build_unit.loader import compile_file
    from build_unit.record import latest, read
    dsc = compile_file(tools / "ci.build", dialect_name="build_unit",
                       label="@tools/ci.build",
                       search_paths=[build, RULES_DIR]).dsc
    got = read(latest(build / ".build", "ci.build"), dsc)
    assert got.header_verified
    return {k.slots["step"]: k.slots["step_key"] for k in got.tape["StepKey"]}


# ── the graph, and its leaves ────────────────────────────────────────────────

def test_a_graph_in_a_root_builds_a_target_in_the_build_root(scratch):
    """`build @tools/ci.build TARGET`: the graph is the root's, the products and
    outputs the build root's, and the graph's import is the build root's own
    buildfile."""
    build, tools = scratch
    assert main(["--root", str(build), "@tools/ci.build",
                 "out.txt", "local.txt", "shared.txt"]) == 0
    assert (build / "out.txt").read_text() == "from the tooling root\n"
    assert (build / "local.txt").read_text() == "from the build root\n"
    assert (build / "shared.txt").read_text() == "from the build root\n"
    assert not (tools / "out.txt").exists()


def test_editing_a_rooted_leaf_moves_exactly_the_steps_that_read_it(scratch):
    """The name stays symbolic in the key; the digest is the file's."""
    build, tools = scratch
    assert main(["--root", str(build), "@tools/ci.build", "out.txt", "local.txt"]) == 0
    before = _keys(build, tools)
    (tools / "data.txt").write_text("edited\n")
    assert main(["--root", str(build), "@tools/ci.build", "out.txt", "local.txt"]) == 0
    after = _keys(build, tools)
    assert after["copy"] != before["copy"]
    assert after["local"] == before["local"]
    assert (build / "out.txt").read_text() == "edited\n"


def test_moving_the_root_moves_no_key(scratch, tmp_path):
    """No machine path enters a key: the same files under another checkout key
    the same."""
    build, tools = scratch
    assert main(["--root", str(build), "@tools/ci.build", "out.txt"]) == 0
    before = _keys(build, tools)
    moved = tmp_path / "elsewhere"
    shutil.copytree(tools, moved)
    (build / "build.ini").write_text(f"[roots]\ntools = {moved}\n")
    shutil.rmtree(build / ".build")
    assert main(["--root", str(build), "@tools/ci.build", "out.txt"]) == 0
    assert _keys(build, moved)["copy"] == before["copy"]


def test_a_root_build_ini_does_not_name_is_refused_by_name(scratch, capsys):
    build, tools = scratch
    (tools / "ci.build").write_text(CI.replace("@tools/data.txt", "@nope/data.txt"))
    assert main(["--root", str(build), "@tools/ci.build", "out.txt"]) != 0
    assert "names no root `nope`" in capsys.readouterr().err


def test_a_path_that_climbs_out_of_its_root_resolves_nothing(scratch, tmp_path):
    build, tools = scratch
    (tmp_path / "secret.txt").write_text("outside\n")
    (tools / "ci.build").write_text(CI.replace("@tools/data.txt", "@tools/../secret.txt"))
    assert main(["--root", str(build), "@tools/ci.build", "out.txt"]) != 0
    assert not (build / "out.txt").exists()


def test_a_recipe_naming_a_root_build_ini_does_not_name_fails(scratch):
    """Refused before the step runs, naming the token and the roots there
    are."""
    from build_unit.handlers import EffectError
    build, tools = scratch
    (tools / "ci.build").write_text(CI.replace("{{root:tools}}/data.txt",
                                               "{{root:nope}}/data.txt"))
    with pytest.raises(EffectError, match=r"\{root:nope\}.*has tools"):
        main(["--root", str(build), "@tools/ci.build", "out.txt"])
    assert not (build / "out.txt").exists()


def test_a_target_in_a_root_build_ini_does_not_name_is_refused(scratch, capsys):
    build, _ = scratch
    assert main(["--root", str(build), "@nope/ci.build", "out.txt"]) == 1
    assert "names no root `nope`" in capsys.readouterr().err


def test_leaves_names_a_rooted_leaf_by_its_name(scratch, capsys):
    """A CI selector reads `--leaves` and must tell the two roots apart."""
    build, _ = scratch
    assert main(["--root", str(build), "--leaves", "@tools/ci.build", "out.txt"]) == 0
    assert "@tools/data.txt" in capsys.readouterr().out.split()


def test_a_dry_run_resolves_a_root(scratch, capsys):
    build, tools = scratch
    assert main(["--root", str(build), "--dry-run", "@tools/ci.build", "out.txt"]) == 0
    assert f"cp {tools.resolve()}/data.txt out.txt" in capsys.readouterr().out


# ── step sugar ───────────────────────────────────────────────────────────────

def test_sugar_reads_a_rooted_file_and_a_rooted_glob():
    """`@NAME/path` is a root's file, not a fileset: a fileset's name has no
    `/`. A recipe names the root `{{root:NAME}}`, like every harness token."""
    text = expand("step s\n"
                  "  run   sh {{root:tools}}/gen.sh out.txt\n"
                  "  reads @tools/gen.sh @tools/conf/*.cfg\n"
                  "  makes out.txt\n", label="s.build").text
    assert 'product: "@tools/gen.sh"' in text
    assert 'argv: "sh {{root:tools}}/gen.sh out.txt"' in text
    assert 'emit Glob logical pattern: "@tools/conf/*.cfg"' in text


def test_a_sugared_graph_in_a_root_builds(scratch):
    build, tools = scratch
    (tools / "conf").mkdir()
    (tools / "conf" / "a.cfg").write_text("a\n")
    (tools / "s.build").write_text(
        "step out.txt\n"
        "  run   cp {{root:tools}}/data.txt out.txt\n"
        "  reads @tools/data.txt @tools/conf/*.cfg\n"
        "  makes out.txt\n")
    assert main(["--root", str(build), "@tools/s.build", "out.txt"]) == 0
    assert (build / "out.txt").read_text() == "from the tooling root\n"


# ── a deployment: committed content only, and both refs recorded ─────────────

def test_an_uncommitted_rooted_leaf_is_unsatisfiable(deployed, capsys):
    build, tools = deployed
    (tools / "late.txt").write_text("not committed\n")
    (tools / "ci.build").write_text(CI.replace("@tools/data.txt", "@tools/late.txt")
                                    .replace("/data.txt", "/late.txt"))
    commit(tools, "graph reads late.txt; late.txt itself stays untracked")
    git(tools, "rm", "-q", "--cached", "late.txt")
    git(tools, "commit", "-q", "-m", "untrack late.txt")
    assert main(["--root", str(build), "@tools/ci.build", "out.txt"]) != 0
    assert not (build / "out.txt").exists()
    assert "late.txt is in root tools's checkout but not in the ref" in capsys.readouterr().err


def test_an_uncommitted_edit_to_a_root_does_not_reach_the_build(deployed):
    build, tools = deployed
    (tools / "data.txt").write_text("edited, not committed\n")
    assert main(["--root", str(build), "@tools/ci.build", "out.txt"]) == 0
    assert (build / "out.txt").read_text() == "from the tooling root\n"


def test_the_record_names_both_refs_and_replays(deployed):
    build, tools = deployed
    assert main(["--root", str(build), "@tools/ci.build", "out.txt"]) == 0
    from build_unit.loader import compile_file
    from build_unit.record import latest, read
    record = latest(build / ".build", "ci.build")
    dsc = compile_file(tools / "ci.build", dialect_name="build_unit",
                       label="@tools/ci.build", search_paths=[build, RULES_DIR]).dsc
    got = read(record, dsc)
    refs = {p.slots["subject"]: p.slots["val"] for p in got.tape["Provenance"]
            if p.slots.get("kind") == "root" and p.slots.get("attr") == "ref"}
    assert refs == {".": git(build, "rev-parse", "HEAD"),
                    "@tools": git(tools, "rev-parse", "HEAD")}
    assert main(["--root", str(build), "--replay", str(record), "@tools/ci.build"]) == 0


# ── carry ────────────────────────────────────────────────────────────────────

@pytest.fixture
def carrying(tmp_path, monkeypatch):
    """Both roots in git and read in place, so a carry has revisions to cross."""
    return _trees(tmp_path, monkeypatch, "[roots]\ntools = ../tools\n", with_git=True)


def _at(build: Path, rev: str, *extra: str) -> list[str]:
    return ["--root", str(build), "-D", f"commit={rev}", "--revision", "commit",
            *extra, "@tools/ci.build", "out.txt"]


def test_a_carry_holds_when_no_rooted_leaf_moved(carrying, capsys):
    """A change to a file the step does not read carries it."""
    build, tools = carrying
    x = git(build, "rev-parse", "HEAD")
    assert main(_at(build, x)) == 0
    (build / "README").write_text("unrelated\n")
    y = commit(build, "Y")
    capsys.readouterr()
    assert main(_at(build, y)) == 0
    assert "carry[copy]" in capsys.readouterr().err


def test_a_step_is_not_carried_across_a_change_to_a_rooted_leaf_it_reads(carrying, capsys):
    build, tools = carrying
    x = git(build, "rev-parse", "HEAD")
    assert main(_at(build, x)) == 0
    (tools / "data.txt").write_text("the script moved\n")
    commit(tools, "edit data.txt")
    (build / "README").write_text("unrelated\n")
    y = commit(build, "Y")
    capsys.readouterr()
    assert main(_at(build, y)) == 0
    assert "carry[copy]" not in capsys.readouterr().err
    assert (build / "out.txt").read_text() == "the script moved\n"


def test_a_guard_on_a_root_refuses_a_carry(carrying, capsys):
    """`--carry-guard @tools/<glob>`: files no key folds, in the tooling root."""
    build, tools = carrying
    (tools / "fleet.cfg").write_text("one\n")
    commit(tools, "fleet.cfg")
    x = git(build, "rev-parse", "HEAD")
    assert main(_at(build, x, "--carry-guard", "@tools/*.cfg")) == 0
    (tools / "fleet.cfg").write_text("two\n")
    commit(tools, "the fleet changed")
    (build / "README").write_text("unrelated\n")
    y = commit(build, "Y")
    capsys.readouterr()
    assert main(_at(build, y, "--carry-guard", "@tools/*.cfg")) == 0
    err = capsys.readouterr().err
    assert "carry[copy]" not in err
    assert "@tools/fleet.cfg" in err


# ── a placed step reads the host's copy ──────────────────────────────────────

INI = """
[tools]
ssh = /usr/bin/ssh
scp = /usr/bin/scp
docker = /usr/bin/docker

[repo]
sync = git -C {root} fetch --quiet origin {ref} && git -C {root} reset --quiet --hard {ref}

[hosts]
host-arm64-linux = /ds-build/ds
"""

TOOLS = named_roots.Root("tools", Path("/c/tools"), Path("/c/tools.slots/ref"),
                         "0123456789abcdef", {"host-arm64-linux": "/ds-build/ds-release"})


@pytest.fixture
def cp(tmp_path, monkeypatch):
    (tmp_path / "build.ini").write_text(INI)
    monkeypatch.setenv("BUILD_INI", str(tmp_path / "build.ini"))
    monkeypatch.delenv(remote.RUN_ID_ENV, raising=False)
    return remote.load(tmp_path)


def test_a_host_reads_its_own_copy_of_a_root_beside_its_checkout(cp, monkeypatch):
    target = remote.parse_target("host-arm64-linux")
    assert remote.root_tree(cp, target, TOOLS) == "/ds-build/ds-release.slots/ref"
    monkeypatch.setenv(remote.RUN_ID_ENV, "r1")
    assert remote.root_tree(cp, target, TOOLS) == "/ds-build/ds-release.runs/r1/ref"


def test_the_copy_is_cloned_and_synced_to_the_roots_ref(cp):
    cmd = remote.root_prepare_argv(cp, remote.parse_target("host-arm64-linux"), TOOLS)[-1]
    assert "git clone -q --no-hardlinks /ds-build/ds-release /ds-build/ds-release.slots/ref" in cmd
    assert "reset --quiet --hard 0123456789abcdef" in cmd


def test_a_host_without_a_copy_is_refused(cp):
    with pytest.raises(remote.ConfigError, match=r"\[roots.tools.hosts\]"):
        remote.root_tree(cp, remote.parse_target("host-amd64-linux"), TOOLS)


def test_a_container_step_mounts_a_root_read_only(cp):
    """A step that writes into a root fails: the mount is `:ro`."""
    cmd = remote.run_argv(cp, remote.parse_target("host-arm64-linux|ds-build:latest"),
                          "python3 {root:tools}/gate.py", ref="abc",
                          roots={"tools": "/ds-build/ds-release.slots/ref"}, handle="build-test")[-1]
    assert "/ds-build/ds-release.slots/ref:/ds-tools:ro" in cmd
    assert "python3 /ds-tools/gate.py" in cmd
    assert "{root:" not in cmd


def test_a_bare_host_step_reads_the_hosts_copy(cp):
    cmd = remote.run_argv(cp, remote.parse_target("host-arm64-linux"),
                          "python3 {root:tools}/gate.py", ref="abc",
                          roots={"tools": "/ds-build/ds-release.slots/ref"})[-1]
    assert "python3 /ds-build/ds-release.slots/ref/gate.py" in cmd
    assert ":ro" not in cmd


def test_a_placed_steps_rooted_leaf_is_named_for_the_host_to_answer():
    """The coordinator's path to a root is no path on a host: a placed step's
    rooted input becomes `{root:NAME}/path`, which `run_argv` fills in."""
    assert effects._placed_leaf("@tools/scripts/gate.py") == "{root:tools}/scripts/gate.py"
    assert effects._placed_leaf("src/a.c") == "src/a.c"


def test_a_rooted_name_is_a_root_and_a_path_inside_it():
    assert named_roots.split("@tools/a/b.py") == ("tools", "a/b.py")
    assert named_roots.split("@tools/../x") is None
    assert named_roots.split("@tools//etc/passwd") is None
    assert named_roots.split("@tools") is None
    assert named_roots.split("tools/a") is None
