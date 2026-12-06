"""Prospective W6 history is explicit; legacy and reserved drafts stay distinct."""

import pytest

from engine.migrations.v031_education import TABLES
from engine.semantics import EDUCATION_SEMANTICS_VERSION, UnsupportedEngineSemantics, validate_engine_semantics_version
from engine.store import Store
from research.export_bundle import export_bundle, validate_bundle
from research.hashing import HashContractError, canonical_hashes, load_hash_contract, verify_hash_contract


def test_reserved_population_draft_is_not_reinterpreted_as_education():
    assert validate_engine_semantics_version(20) == 20
    with pytest.raises(UnsupportedEngineSemantics, match="21"):
        validate_engine_semantics_version(21)
    assert validate_engine_semantics_version(EDUCATION_SEMANTICS_VERSION) == 22


def test_new_education_tables_are_authoritative_and_exported(tmp_path):
    store = Store(str(tmp_path / "education.db"))
    try:
        store.init_run_meta("education", 42, {"engine_semantics_version": 22})
        contract = verify_hash_contract(store)
        assert contract["contract_id"] == "hash-contract-v12"
        assert TABLES <= set(contract["tables"]["authoritative"])
        assert [row["name"] for row in store.query(
            "PRAGMA index_info(ix_education_attendance_enrollment)")] == ["enrollment_id", "session_id"]
        before = canonical_hashes(store)
        store.insert("education_curricula", curriculum_key="labor", version=1, skill_key="labor",
                     session_minutes=60, required_minutes=120, xp_numerator=1, xp_denominator=6,
                     min_teacher_level=1, learners_per_teacher=2)
        assert canonical_hashes(store)["authoritative_sha256"] != before["authoritative_sha256"]
        bundle = export_bundle(store, tmp_path / "exports")
        manifest = validate_bundle(bundle, database=store)
        assert manifest["contract_id"] == "hash-contract-v12"
        assert manifest["tables"]["education_curricula"]["row_count"] == 1
        assert TABLES <= set(manifest["tables"])
        with pytest.raises(HashContractError, match="requires hash-contract-v12"):
            canonical_hashes(store, load_hash_contract("research/hash-contract-v7.json"))
    finally:
        store.close()


def test_legacy_empty_extension_is_compatible_but_populated_education_is_refused(tmp_path):
    store = Store(str(tmp_path / "legacy.db"))
    try:
        store.init_run_meta("legacy", 42, {"engine_semantics_version": 20})
        before = canonical_hashes(store)
        assert before["contract_id"] == "hash-contract-v7"
        assert not TABLES & set(before["tables"])
        store.insert("education_curricula", curriculum_key="labor", version=1, skill_key="labor",
                     session_minutes=60, required_minutes=120, xp_numerator=1, xp_denominator=6,
                     min_teacher_level=1, learners_per_teacher=2)
        with pytest.raises(HashContractError, match="populated education history"):
            canonical_hashes(store)
    finally:
        store.close()
