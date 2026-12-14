# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""The suite runs as a step of a build (release.build's `suite`), and a build
that names a run id puts it in its environment. A test sees none of what a
build reads from its environment unless it sets it (conftest.py)."""
import os

from build_unit import remote
from build_unit.cache import STORE_ENV
from build_unit.effects import STEP_TIMEOUT_ENV
from build_unit.placement import INI_ENV


def test_no_build_environment_reaches_a_test():
    named = (remote.RUN_ID_ENV, INI_ENV, STEP_TIMEOUT_ENV, STORE_ENV)
    assert [name for name in named if name in os.environ] == []


def test_a_test_runs_in_slot_trees_unless_it_names_a_run_id(monkeypatch):
    assert remote.run_id() == ""
    monkeypatch.setenv(remote.RUN_ID_ENV, "a-run")
    assert remote.run_id() == "a-run"
