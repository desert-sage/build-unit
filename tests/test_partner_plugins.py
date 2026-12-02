# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""A partner is a plugin (partner.py): `build` names none and finds what is
installed. With none installed, `build` runs as an ordinary build system. A
partner's flags exist exactly when it is installed, and a build that asks for
no partner never touches the partner machinery.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit import partner                                   # noqa: E402
from build_unit.cli import main                                  # noqa: E402
from build_unit.partner import PartnerError, Plugin, Run         # noqa: E402


class Fake(Plugin):
    """A partner that records what it was asked, and refuses if told to."""

    def __init__(self, name: str, refuse: str | None = None) -> None:
        self.name = name
        self.refuse = refuse
        self.started = False

    def add_arguments(self, parser) -> None:
        parser.add_argument(f"--{self.name}", metavar="FILE")

    def selected(self, args):
        value = getattr(args, self.name)
        return Path(value).name if value else None

    def start(self, args, root, search) -> Run:
        self.started = True
        raise PartnerError(self.refuse or f"{self.name} has nothing to run")


def test_with_no_partner_build_has_no_partner_flags(capsys):
    with pytest.raises(SystemExit) as e:
        main(["--help"], partners=[])
    assert e.value.code == 0
    assert "--wey" not in capsys.readouterr().out


def test_a_partners_flag_is_refused_when_it_is_not_installed(capsys):
    """A partner's flag is refused when the partner is not installed, rather
    than ignored."""
    with pytest.raises(SystemExit) as e:
        main(["--wey", "world.wey"], partners=[])
    assert e.value.code == 2
    assert "--wey" in capsys.readouterr().err


def test_an_installed_partner_adds_its_flags(capsys):
    with pytest.raises(SystemExit):
        main(["--help"], partners=[Fake("watch")])
    assert "--watch" in capsys.readouterr().out


def test_two_partners_at_once_are_refused_before_anything_starts(tmp_path, capsys):
    a, b = Fake("watch"), Fake("guard")
    rc = main(["--root", str(tmp_path), "--watch", "w.f", "--guard", "g.f"],
              partners=[a, b])
    assert rc == 1
    assert "one partner at a time" in capsys.readouterr().err
    assert not a.started and not b.started


def test_an_installed_partner_not_asked_for_is_not_started(tmp_path):
    """No build file and no partner flag: the run stops for want of a build
    file, as it would with nothing installed, and the partner is never asked
    to start."""
    quiet = Fake("watch")
    assert main(["--root", str(tmp_path)], partners=[quiet]) == 1
    assert not quiet.started


def test_a_partner_that_cannot_be_loaded_says_so(monkeypatch, capsys):
    """An installed partner that will not import stops the run, naming the
    partner."""

    class Broken:
        name, value = "wey", "wey:PLUGIN"

        def load(self):
            raise ImportError("no module named 'wey'")

    import importlib.metadata
    monkeypatch.setattr(importlib.metadata, "entry_points",
                        lambda group: [Broken()] if group == partner.ENTRY_POINTS else [])
    assert main(["--help"]) == 1
    err = capsys.readouterr().err
    assert "'wey'" in err and "cannot be loaded" in err
