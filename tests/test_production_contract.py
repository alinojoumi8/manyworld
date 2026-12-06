"""Prospective v13 contract; old schema and recorded hashes remain compatible."""
import hashlib
from contextlib import closing
import sqlite3

import pytest

from engine.migrations import registry
from engine.migrations.v032_production_network import TABLES
from engine.semantics import validate_engine_semantics_version, UnsupportedEngineSemantics
from engine.store import Store
from research.hashing import canonical_hashes, load_hash_contract, HashContractError, verify_hash_contract
from research.export_bundle import export_bundle, validate_bundle


def test_registered_semantics_and_v13_export(tmp_path):
    assert validate_engine_semantics_version(23)==23
    with pytest.raises(UnsupportedEngineSemantics):
        validate_engine_semantics_version(21)
    store=Store(str(tmp_path/"production.db"))
    try:
        store.init_run_meta("production",1,{"engine_semantics_version":23})
        proof=verify_hash_contract(store)
        assert proof["contract_id"]=="hash-contract-v13"
        assert TABLES<=set(proof["tables"]["authoritative"])
        with pytest.raises(HashContractError,match="requires hash-contract-v13"):
            canonical_hashes(store,load_hash_contract("research/hash-contract-v12.json"))
        bundle=export_bundle(store,tmp_path/"bundles")
        receipt=validate_bundle(bundle,database=store)
        assert receipt["contract_id"]=="hash-contract-v13"
        assert TABLES<=set(receipt["tables"])
    finally:
        store.close()


def test_schema31_upgrade_preserves_source_and_prior_v12_table_content(tmp_path,monkeypatch):
    path=tmp_path/"historical.db"
    with monkeypatch.context() as historical:
        historical.setattr("engine.schema.SCHEMA_VERSION",31)
        historical.setattr("engine.store.SCHEMA_VERSION",31)
        store=Store(str(path))
        try:
            store.init_run_meta("education",1,{"engine_semantics_version":22})
            before=canonical_hashes(store)
            assert before["contract_id"]=="hash-contract-v12"
            assert store.scalar("SELECT MAX(version) FROM schema_migrations")==31
        finally:
            store.close()
    source_bytes=path.read_bytes()
    # Inject a failure after creating the first new table on a disposable copy.
    failed=tmp_path/"failed-upgrade.db"
    failed.write_bytes(source_bytes)
    original=registry.registered_migrations()
    broken=registry.Migration.create(32,next(m.name for m in original if m.version == 32),
        "CREATE TABLE production_sites (firm_id INTEGER PRIMARY KEY); SELECT * FROM nonexistent_upgrade_probe;")
    with monkeypatch.context() as context:
        context.setattr(registry,"_MIGRATIONS",tuple(broken if m.version == 32 else m for m in original))
        with pytest.raises(registry.MigrationError):
            Store(str(failed))
    with closing(sqlite3.connect(str(failed))) as conn:
        assert conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]==31
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='production_sites'").fetchone()
    store=Store(str(failed))
    try:
        assert store.scalar("SELECT MAX(version) FROM schema_migrations")==33
        after=canonical_hashes(store)
        # A migrated copy honestly records the new schema_version in run_meta.
        # All other authoritative and derived table digests stay identical;
        # the immutable original recording itself retains its exact hash.
        assert {name for name in before["tables"] if before["tables"][name]!=after["tables"][name]}=={"run_meta"}
        assert before["derived_sha256"]==after["derived_sha256"]
        assert not TABLES & set(after["tables"])
    finally:
        store.close()
    assert hashlib.sha256(path.read_bytes()).digest()==hashlib.sha256(source_bytes).digest()


def test_experiment_stops_when_world_does_not_advance():
    from types import SimpleNamespace
    from research.production_network_experiment import _advance
    async def paused():
        return {"tick":3,"paused":"storage"}
    with pytest.raises(RuntimeError,match="did not advance from day 3"):
        _advance(SimpleNamespace(store=SimpleNamespace(tick=3),step=paused))


def test_v13_action_proposal_hash_normalizes_equivalent_key_spelling(tmp_path):
    import json
    from research.hashing import table_digest
    digests=[]
    for i,key in enumerate(("caf\u00e9","cafe\u0301")):
        store=Store(str(tmp_path/f"proposal-{i}.db"))
        try:
            store.init_run_meta("key-proposal",1,{"engine_semantics_version":23})
            store.insert("action_proposals",tick=1,actor_id=1,
                         action_type="purchase_production_input",
                         payload_json=json.dumps({"request_key":key,"quantity":1}))
            digests.append(table_digest(store,"action_proposals"))
        finally:
            store.close()
    assert digests[0]==digests[1]
