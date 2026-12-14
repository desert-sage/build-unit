# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""Step sugar: which lines are sugar, and that DS passes through untouched.

A buildfile without sugar is not touched at all: same bytes, so the same
`dsc_hash` and the same cache entries. These tests hold the boundary between
the two regions.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit.expand import expand                              # noqa: E402

REPO = Path(__file__).resolve().parents[1]

DS_ONLY = """\
schema Todo scope logical:
    \"\"\"A docstring.\"\"\"
    item: String key

rule go:
    Graph
->
    emit Step logical id: "a" tool: "sh" argv: "true"
"""


@pytest.mark.parametrize("src", [
    DS_ONLY,
    DS_ONLY.rstrip("\n"),                       # no trailing newline
    DS_ONLY.replace("\n", "\r\n"),              # CRLF DS is DS's business
    "",
    "\n\n",
])
def test_a_file_without_sugar_is_returned_byte_for_byte(src):
    exp = expand(src, label="t.build")
    assert exp.text == src and not exp.has_sugar
    assert exp.line_map == tuple(range(1, len(src.split("\n")) + 1))
    assert not exp.generated


# The repository's buildfiles written in step sugar; every other one is DS.
SUGARED = {"release.build"}


def _tracked_buildfiles():
    return sorted(p for p in REPO.rglob("*.build")
                  if p.is_file()
                  and not any(part.startswith(".") for part in p.relative_to(REPO).parts))


@pytest.mark.parametrize("path", [p for p in _tracked_buildfiles()
                                  if str(p.relative_to(REPO)) not in SUGARED],
                         ids=lambda p: str(p.relative_to(REPO)))
def test_every_buildfile_in_the_repository_is_unchanged(path):
    """A buildfile with no sugar in the repository is passed through
    unchanged: no line of it is read as sugar."""
    src = path.read_text()
    exp = expand(src, label=path.name)
    assert not exp.has_sugar and exp.text == src


@pytest.mark.parametrize("rel", sorted(SUGARED))
def test_each_sugared_buildfile_is_read_as_sugar(rel):
    """A buildfile SUGARED names exists and is read as sugar, so the list
    names only what it should."""
    exp = expand((REPO / rel).read_text(), label=rel)
    assert exp.has_sugar


def test_a_head_word_inside_a_triple_quoted_string_is_ds():
    src = ('schema S scope logical:\n'
           '    """\n'
           'step this is prose, not a block\n'
           '    """\n'
           '    x: String key\n')
    exp = expand(src, label="t.build")
    assert not exp.has_sugar and exp.text == src


def test_a_head_word_inside_parentheses_is_ds():
    src = "from scheduler import (\nstep\n)\n"
    exp = expand(src, label="t.build")
    assert not exp.has_sugar and exp.text == src


def test_an_indented_head_word_is_ds():
    src = 'rule r:\n    Graph\n->\n    emit Stamp logical step: "a"\n    step\n'
    assert not expand(src, label="t.build").has_sugar


def test_a_head_word_must_be_the_whole_first_word():
    src = "steps are not a head\nstepper\n"
    assert not expand(src, label="t.build").has_sugar


def test_the_comment_before_a_ds_rule_stays_with_it():
    """trailing comment and empty lines leave the block, so the DS region
    gets its own header comment back instead of losing it to the expansion."""
    src = ("step a\n"
           "  run true\n"
           "\n"
           "# about r\n"
           "rule r:\n"
           "    Graph\n"
           "->\n"
           '    emit Stamp logical step: "a"\n')
    exp = expand(src, label="t.build")
    lines = exp.text.split("\n")
    i = lines.index("# about r")
    assert lines[i + 1] == "rule r:"
    assert exp.line_map[i] == 4 and (i + 1) not in exp.generated


def test_the_line_map_points_generated_lines_at_their_cause():
    src = ("rule r:\n"
           "    Graph\n"
           "->\n"
           '    emit Stamp logical step: "a"\n'
           "step a\n"
           "  run true\n"
           "  reads x.c\n")
    exp = expand(src, label="t.build")
    lines = exp.text.split("\n")
    for n in range(1, 5):                       # the DS rule, copied through
        assert exp.line_map[n - 1] == n and n not in exp.generated
    step = lines.index('    emit Step logical id: "a" tool: "true" argv: "true"') + 1
    consumes = lines.index('    emit Consumes logical step: "a" product: "x.c"') + 1
    assert step in exp.generated and exp.line_map[step - 1] == 6
    assert consumes in exp.generated and exp.line_map[consumes - 1] == 7
    assert exp.line_map[lines.index("rule sugar__t__1:")] == 5


def test_a_column_zero_comment_inside_a_block_does_not_end_it():
    src = "step a\n# a note\n  run true\n"
    exp = expand(src, label="t.build")
    assert 'argv: "true"' in exp.text and "# a note" not in exp.text
