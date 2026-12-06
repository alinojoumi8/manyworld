"""W5 cohort exports independently reconcile recorded population and custody."""
import asyncio
import hashlib
from contextlib import closing

import pytest

from engine.store import open_read_only_connection
from research.cohort_report import cohort_report
from research.export_bundle import ExportBundleError, export_bundle
from research.supplier_warning_experiment import create_common_checkpoint
from run_config import load_config

from .test_semantics15_households import _world


@pytest.fixture(scope="module")
def completed_world(tmp_path_factory):
    root = tmp_path_factory.mktemp("cohort-report")
    config = load_config("runs/household-rehearsal.yaml")
    config["checkpoint_dir"] = str(root / "checkpoints")
    config["budget"]["conversation_pairs"] = 0
    path = root / "source.db"
    world = _world(path, config)
    try:
        for _ in range(2):
            asyncio.run(world.step())
    finally:
        world.close()
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    with closing(open_read_only_connection(path, require_closed=True)) as source:
        bundle = export_bundle(source, root / "exports")
    yield path, bundle
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_birth_cohort_is_reconstructed_at_each_committed_day(completed_world):
    path, bundle = completed_world
    with closing(open_read_only_connection(path, require_closed=True)) as source:
        reports = [cohort_report(bundle, tick, database=source) for tick in range(3)]
    assert all(report["source_validated"] for report in reports)
    assert [report["census"]["births"] for report in reports] == [0, 1, 0]
    for tick, report in enumerate(reports):
        assert sum(row["people"] for row in report["cohorts"]) == report["census"]["closing_population"]
        born = [row for row in report["cohorts"] if row["origin"] == "birth"]
        assert born == ([{"origin": "birth", "birth_year": 0, "age_band": "under_6",
                         "people": 1, "unassigned_minors": 0}] if tick else [])
    archive_only = cohort_report(bundle, 2)
    assert archive_only == {**reports[2], "source_validated": False}


@pytest.mark.parametrize("tick", [-1, True, 1.5, 3])
def test_uncommitted_or_invalid_tick_is_refused(completed_world, tick):
    _, bundle = completed_world
    with pytest.raises(ExportBundleError, match="cohort tick|committed"):
        cohort_report(bundle, tick)


def test_legacy_export_cannot_invent_persistent_people(tmp_path):
    source, _ = create_common_checkpoint(tmp_path / "legacy.db")
    try:
        bundle = export_bundle(source, tmp_path / "exports")
        with pytest.raises(ExportBundleError, match="persistent household"):
            cohort_report(bundle, 0)
    finally:
        source.close()


@pytest.mark.parametrize("corruption,match", [
    (("UPDATE population_census SET unassigned_minors=unassigned_minors+1 WHERE tick=1",), "census"),
    # A valid person, but not the child's household member.
    (("UPDATE guardianships SET guardian_agent_id=12",), "guardianship"),
    (("DELETE FROM parent_child_relations",), "identity"),
    (("UPDATE parent_child_relations SET parent_agent_id=12",), "identity"),
    (("UPDATE person_lifecycle SET death_tick=2,life_stage='dead' WHERE agent_id=12",
      "UPDATE agents SET alive=0,died_tick=2 WHERE id=12"), "identity"),
], ids=["census", "custody", "missing-parent", "substituted-parent", "future-death"])
def test_source_consistent_but_invalid_cohort_is_refused(tmp_path, corruption, match):
    config = load_config("runs/household-rehearsal.yaml")
    config["checkpoint_dir"] = str(tmp_path / "checkpoints")
    world = _world(tmp_path / "fixture.db", config)
    try:
        asyncio.run(world.step())
        for statement in corruption:
            world.store.execute(statement)
        bundle = export_bundle(world.store, tmp_path / "exports")
        with pytest.raises(ExportBundleError, match=match):
            cohort_report(bundle, 1, database=world.store)
    finally:
        world.close()
