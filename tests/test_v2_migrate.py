# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""`build --migrate`, the mechanical half of a migration.

The transform needs no engine, only `dsc` to parse. A migrated file still
compiles, and builds under both harnesses.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit.migrate import migrate_source                    # noqa: E402

SEED_ONLY = """\
rule graph:
    BuildRequested r
->
    emit Step logical id: "a.o" tool: "cc" argv: "cc -c a.c"
"""

READS_THE_REQUEST = """\
rule only_when_asked:
    BuildRequested r
    Product p where p.name == r.root
->
    emit Done logical step: r.root
"""


def test_a_pure_seed_becomes_graph():
    out = migrate_source(SEED_ONLY)
    assert "    Graph\n" in out.text and "BuildRequested" not in out.text
    assert "Graph r" not in out.text, (
        "the seed's variable was unused by construction, and DS 0.13 rejects a "
        "written binding nothing references ([LGRA.8.6])")
    assert out.seeds == ["graph"] and not out.kept


def test_a_rule_that_reads_the_request_keeps_it():
    """A rule is a seed when it never uses the bound variable.
    `Product p where p.name == r.root` is demand-dependent and does not become
    `Graph`."""
    out = migrate_source(READS_THE_REQUEST)
    assert "BuildRequested r" in out.text and "Graph" not in out.text
    assert out.kept == ["only_when_asked"] and not out.seeds


def test_the_variable_may_be_read_anywhere_in_the_rule():
    """A use in a later premise counts: the scan covers the whole block, not
    only the actions."""
    src = ('rule r:\n'
           '    BuildRequested req\n'
           '    Step s where s.id == req.root\n'
           '->\n'
           '    emit Done logical step: s.id\n')
    assert migrate_source(src).kept == ["r"]


def test_a_similarly_named_variable_is_not_a_use():
    """The literal `root` in the actions and a rule named `r` are not uses
    of `r`: the scan matches whole names, and skips the rule's own header."""
    src = ('rule r:\n'
           '    BuildRequested r\n'
           '->\n'
           '    emit Step logical id: "root" tool: "cc" argv: "cc root.c"\n')
    assert migrate_source(src).seeds == ["r"]


def test_several_rules_migrate_independently():
    out = migrate_source(SEED_ONLY + "\n" + READS_THE_REQUEST)
    assert out.seeds == ["graph"] and out.kept == ["only_when_asked"]
    assert out.text.count("    Graph\n") == 1
    assert out.text.count("BuildRequested r") == 1


def test_a_where_clause_is_left_alone():
    """`BuildRequested r where …` is reading the request by definition. The
    pattern only matches a bare binding, so anything richer survives untouched
    rather than being half-understood."""
    src = ('rule r:\n'
           '    BuildRequested r where r.root == "all"\n'
           '->\n'
           '    emit Step logical id: "x" tool: "cc" argv: "cc"\n')
    out = migrate_source(src)
    assert out.text == src and not out.seeds


def test_a_file_with_step_sugar_is_refused_not_rewritten():
    """Migrating on the tree writes the file back with `unparse`, which
    would drop its sugar blocks. Sugar writes `Graph` itself, so the file is
    refused, and its text is untouched."""
    src = SEED_ONLY + "\nstep a\n  run true\n"
    out = migrate_source(src)
    assert out.refused and out.text == src and not out.seeds


def test_a_comment_survives_a_migration():
    src = "# the graph\n" + SEED_ONLY.replace("    BuildRequested r\n",
                                              "    # seeded\n    BuildRequested r\n")
    out = migrate_source(src)
    assert out.seeds == ["graph"]
    assert "# the graph" in out.text and "# seeded" in out.text


def test_migrating_twice_changes_nothing_the_second_time():
    once = migrate_source(SEED_ONLY)
    twice = migrate_source(once.text)
    assert twice.text == once.text and not twice.seeds


# `loader.BUILD_SUFFIXES` is `.build` alone; the assertion below is that
# another extension is not accepted.


def test_the_retired_extension_is_not_a_build_file(tmp_path):
    """A file with another suffix is an ordinary file, asserted at the
    loader, which decides, not only by `BUILD_SUFFIXES`'s contents.
    """
    from build_unit.loader import BUILD_SUFFIXES, compile_file, find_build_files
    old = tmp_path / "demo.bu"
    old.write_text(SEED_ONLY)
    (tmp_path / "kept.build").write_text(SEED_ONLY)

    assert find_build_files(tmp_path) == [tmp_path / "kept.build"], (
        "find_build_files picked up the retired extension")
    assert old.suffix not in BUILD_SUFFIXES
    with pytest.raises(ValueError):
        compile_file(old, dialect_name="build_unit")


# ── the one that needs an engine ────────────────────────────────────────────

def test_a_migrated_file_still_compiles_and_builds(tmp_path, capsys):
    """A migrated real graph builds."""
    pytest.importorskip("pyds")
    import shutil
    if not shutil.which("cc"):
        pytest.skip("no cc")
    from build_unit.cli import main

    # The transform: a seed rule becoming a Graph rule, in a file that still
    # compiles and still builds afterwards.
    (tmp_path / "demo.build").write_text(
        'rule graph:\n'
        '    BuildRequested r\n'
        '->\n'
        '    emit Step     logical id: "hello" tool: "cc" '
        'argv: "cc -o hello hello.c"\n'
        '    emit Output   logical name: "hello" step: "hello" pathname: "hello"\n'
        '    emit Consumes logical step: "hello" product: "hello.c"\n')
    (tmp_path / "hello.c").write_text("int main(void){return 0;}\n")

    assert main(["--root", str(tmp_path), "--migrate"]) == 0
    assert "    Graph\n" in (tmp_path / "demo.build").read_text()
    capsys.readouterr()

    assert main(["--root", str(tmp_path), "hello"]) == 0
    assert (tmp_path / "hello").is_file()


def test_dry_run_migrate_writes_nothing(tmp_path, capsys):
    (tmp_path / "demo.build").write_text(SEED_ONLY)
    assert main_migrate_dry(tmp_path) == 0
    assert "BuildRequested" in (tmp_path / "demo.build").read_text(), (
        "a dry run rewrote the file")
    assert "→ Graph" in capsys.readouterr().out


def main_migrate_dry(root: Path) -> int:
    pytest.importorskip("pyds")
    from build_unit.cli import main
    return main(["--root", str(root), "--migrate", "--dry-run"])
