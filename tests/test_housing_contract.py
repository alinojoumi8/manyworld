"""Schema-33 and frozen Semantics 23 hash-contract compatibility."""
from __future__ import annotations

import hashlib
import json
from contextlib import closing
import sqlite3

import pytest

from engine.actions import VALID_TYPES
from engine.commands.registry import CommandValidationError, default_registry
from engine.migrations import registry
from engine.migrations.v033_housing_construction import TABLES
from engine.store import Store
from research.hashing import HashContractError, canonical_hashes, load_hash_contract, verify_hash_contract
from research.export_bundle import export_bundle, validate_bundle


def test_v14_classifies_new_journals(tmp_path):
    with closing(Store(str(tmp_path/"housing.db"))) as store:
        store.init_run_meta("housing",1,{"engine_semantics_version":24})
        proof = verify_hash_contract(store)
        assert proof["contract_id"] == "hash-contract-v14"
        assert TABLES <= set(proof["tables"]["authoritative"])
        bundle = export_bundle(store,tmp_path/"exports")
        assert validate_bundle(bundle,database=store)["contract_id"] == "hash-contract-v14"


def test_schema32_source_hashes_survive_additive_upgrade(tmp_path, monkeypatch):
    source = tmp_path/"native-v32.db"
    with monkeypatch.context() as old:
        old.setattr("engine.schema.SCHEMA_VERSION",32)
        old.setattr("engine.store.SCHEMA_VERSION",32)
        with closing(Store(str(source))) as store:
            store.init_run_meta("production",1,{"engine_semantics_version":23})
            before = canonical_hashes(store)
            assert before["contract_id"] == "hash-contract-v13"
            assert store.scalar("SELECT MAX(version) FROM schema_migrations") == 32
    source_bytes = source.read_bytes()
    upgrade = tmp_path/"upgrade.db"
    upgrade.write_bytes(source_bytes)
    original = registry.registered_migrations()
    broken = registry.Migration.create(33,original[-1].name,
        "CREATE TABLE construction_material_terms(project_id INTEGER PRIMARY KEY); SELECT * FROM missing_probe;")
    with monkeypatch.context() as context:
        context.setattr(registry,"_MIGRATIONS",(*original[:-1],broken))
        with pytest.raises(registry.MigrationError):
            Store(str(upgrade))
    with closing(sqlite3.connect(str(upgrade))) as conn:
        assert conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0] == 32
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='construction_material_terms'").fetchone()
    with closing(Store(str(upgrade))) as store:
        assert store.scalar("SELECT MAX(version) FROM schema_migrations") == 33
        after = canonical_hashes(store)
        assert after["contract_id"] == "hash-contract-v13"
        assert {name for name in before["tables"] if before["tables"][name] != after["tables"][name]} == {"run_meta"}
        assert before["derived_sha256"] == after["derived_sha256"]
        assert not TABLES & set(after["tables"])
    assert hashlib.sha256(source.read_bytes()).digest() == hashlib.sha256(source_bytes).digest()


def test_new_commands_are_strictly_prospective():
    commands = default_registry(VALID_TYPES)
    payload = {"dedupe_key":"material-001","project_id":1,"product_key":"stone","units_per_work":2}
    with pytest.raises(CommandValidationError):
        commands.validate("specify_construction_materials",payload,23)
    commands.validate("specify_construction_materials",payload,24)
    with pytest.raises(CommandValidationError):
        commands.validate("specify_construction_materials",{**payload,"units_per_work":True},24)
    work = {"dedupe_key":"work-0001","project_id":1,"work_units":2,"supplier_firm_id":3}
    with pytest.raises(CommandValidationError):
        commands.validate("perform_construction_work",work,23)
    definition, validated = commands.validate("perform_construction_work",work,24)
    assert "supplier_firm_id" in definition.model.model_fields
    assert validated["supplier_firm_id"] == 3
    assert "supplier_firm_id" not in commands.resolve("perform_construction_work",23).model.model_fields


def test_v14_cannot_remove_maintained_housing_redactions(tmp_path):
    modified = load_hash_contract("research/hash-contract-v14.json")
    modified["default_export_redactions"].pop("housing_rent_settlements")
    path = tmp_path / "altered-contract.json"
    path.write_text(json.dumps(modified), encoding="utf-8")
    with closing(Store(str(tmp_path / "housing.db"))) as store:
        store.init_run_meta("housing", 1, {"engine_semantics_version": 24})
        with pytest.raises(HashContractError, match="requires hash-contract-v14"):
            export_bundle(store, tmp_path / "exports", contract_path=path)


def test_older_contract_cannot_exclude_populated_housing_extension(tmp_path):
    with closing(Store(str(tmp_path / "legacy-with-new-journal.db"))) as store:
        store.init_run_meta("legacy", 1, {"engine_semantics_version": 8})
        store.commit()
        # Simulate internally inconsistent metadata and storage in a disposable
        # fixture; a caller-supplied legacy classification must still refuse.
        store.conn.execute("PRAGMA foreign_keys=OFF")
        store.conn.execute("INSERT INTO construction_material_terms(project_id,tick,product_key,units_per_work) VALUES (1,0,'stone',1)")
        contract = load_hash_contract("research/hash-contract-v1.json")
        contract["excluded_tables"].append("construction_material_terms")
        with pytest.raises(HashContractError, match="populated housing history requires hash-contract-v14"):
            verify_hash_contract(store, contract)
