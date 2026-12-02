# SPDX-FileCopyrightText: 2026 Dan Finster and the Desert Sage Contributors
# SPDX-License-Identifier: BSD-4-Clause OR AGPL-3.0-or-later
"""A schema's own name, and the harness's one place that resolves it.

DS names a library's schema by the library's import path and its name
([LIMP.13.1]) wherever an artefact, a recording or a host names it
([LIMP.13.2], [NFCT.1.4.2]). The harness spells the schemas it knows by name;
`build_unit/names.py` turns that into the program's own name. These pin the
rule, and that a buildfile importing the scheduler is asserted into and read
by the harness through it.
"""
import sys
from pathlib import Path

import pytest

pyds = pytest.importorskip("pyds")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_unit import Registry, names                            # noqa: E402
from build_unit.cli import DIALECT_FILE, RULES_DIR                # noqa: E402
from build_unit.loader import compile_source                      # noqa: E402
from build_unit.session import Session                            # noqa: E402


# ── the rule ─────────────────────────────────────────────────────────────────

def test_a_librarys_schema_is_its_path_and_its_name():
    n = names.Names({"scheduler.Graph", "scheduler.Step", "partner.BuildStep", "Todo"})
    assert n.own("Graph") == "scheduler.Graph"
    assert n.own("BuildStep") == "partner.BuildStep"


def test_a_schema_of_the_program_itself_keeps_its_name():
    """The program's own schemas, and a scheduler compiled as the program
    (as a test of the rules does), are bare ([LIMP.13.1]'s first row)."""
    n = names.Names({"Graph", "Step", "partner.BuildStep", "Todo"})
    assert n.own("Graph") == "Graph"
    assert n.own("Todo") == "Todo"
    assert n.own("BuildStep") == "partner.BuildStep"


def test_an_own_name_passes_through():
    n = names.Names({"scheduler.Graph"})
    assert n.own("scheduler.Graph") == "scheduler.Graph"
    assert n.own("plant.sensors.Reading") == "plant.sensors.Reading"


def test_a_name_two_libraries_declare_is_refused_not_guessed(tmp_path, declared_dirs):
    """`Quiescent` is the scheduler's, and a partner may declare its own. An
    engine holding both is ambiguous, and the bare name is refused rather than
    resolved to one of them."""
    (tmp_path / "gauge.ds").write_text("schema Quiescent scope logical:\n"
                                       "    id: String key\n")
    names.declare(tmp_path)
    assert set(names.declared()["Quiescent"]) == {"scheduler", "gauge"}
    n = names.Names({"scheduler.Quiescent", "gauge.Quiescent"})
    with pytest.raises(names.AmbiguousSchema, match="Quiescent"):
        n.own("Quiescent")
    assert names.Names({"gauge.Quiescent"}).own("Quiescent") == "gauge.Quiescent"


def test_the_harness_schemas_are_read_from_the_rules_themselves(declared_dirs):
    """build-unit's own rules are the scheduler and the partner contract, and
    declare nothing of any partner's."""
    d = names.declared()
    assert d["Graph"] == ("scheduler",)
    assert d["BuildStep"] == ("partner",)
    assert d["Quiescent"] == ("scheduler",)
    assert "World" not in d and "Seen" not in d


@pytest.fixture
def declared_dirs(monkeypatch):
    """A partner's `declare` for the length of one test: the list it appends
    to is this test's, and the cache is cleared on the way in and out."""
    monkeypatch.setattr(names, "_DECLARED", [])
    names.declared.cache_clear()
    yield
    names.declared.cache_clear()


def test_a_partners_rules_are_named_once_it_declares_them(tmp_path, declared_dirs):
    """A partner installed apart ships its rules in its own package, which this
    module cannot find by itself. Until declared, its schemas are no library's;
    declared, they resolve as build-unit's own do."""
    (tmp_path / "gauge.ds").write_text("schema Dial scope logical:\n"
                                       "    id: String key\n"
                                       "schema Quiescent scope logical:\n"
                                       "    id: String key\n")
    assert "Dial" not in names.declared()
    names.declare(tmp_path)
    d = names.declared()
    assert d["Dial"] == ("gauge",)
    assert "gauge" in d["Quiescent"] and "scheduler" in d["Quiescent"]
    assert names.Names({"gauge.Dial"}).own("Dial") == "gauge.Dial"


def test_declaring_a_directory_again_or_build_units_own_changes_nothing(tmp_path,
                                                                        declared_dirs):
    (tmp_path / "gauge.ds").write_text("schema Dial scope logical:\n"
                                       "    id: String key\n")
    names.declare(tmp_path)
    once = names.declared()
    names.declare(tmp_path)
    names.declare(RULES_DIR)
    assert names.declared() == once
    assert once["Dial"] == ("gauge",) and once["Graph"] == ("scheduler",)


# ── a buildfile that imports the scheduler, through the harness ─────────────

@pytest.fixture(scope="module")
def dialect_name():
    from build_unit.loader import register_dialect
    if not DIALECT_FILE.is_file():
        pytest.skip(f"no dialect at {DIALECT_FILE}")
    return register_dialect(DIALECT_FILE)


GRAPH = """
rule graph:
    Graph
->
    emit Step     logical id: "s" tool: "true" argv: "true"
    emit Output   logical name: "s.out" step: "s" pathname: "s.out"
"""


def _compiled(dialect_name):
    return compile_source(GRAPH, label="names.build", dialect_name=dialect_name,
                          search_paths=[RULES_DIR])


def test_the_artefact_names_the_schedulers_schemas_by_their_own_names(dialect_name):
    out = _compiled(dialect_name)
    assert "scheduler.Graph" in out.schemas and "scheduler.Step" in out.schemas
    assert "Graph" not in out.schemas


def test_an_engine_refuses_the_bare_name(dialect_name):
    """A raw engine holds `scheduler.Graph`, and the bare `Graph` names
    nothing in it."""
    with pyds.Engine() as eng:
        eng.load_dsc(_compiled(dialect_name).dsc)
        with pytest.raises(KeyError, match="Graph"):
            eng.assert_("Graph", id="graph")


def test_the_harness_asserts_and_reads_an_imported_schema_by_its_spelling(dialect_name):
    with pyds.Engine() as raw:
        raw.load_dsc(_compiled(dialect_name).dsc)
        s = Session(raw, Registry()).attach()
        s.engine.assert_("Graph", id="graph")          # resolved: scheduler.Graph
        s.engine.pump()
        step = s.tape["Step"].one(id="s")
        assert step is not None, "the graph did not expand: Graph was not asserted"
        assert step.schema == "scheduler.Step", step.schema
        # The own name reads the same rows; the tape keeps facts under it.
        assert s.tape["scheduler.Step"].one(id="s").fact_id == step.fact_id
        assert s.tape.exact("scheduler.Step").one(id="s").fact_id == step.fact_id
        assert not s.tape.exact("Step"), "rows were kept under the bare NAME"
