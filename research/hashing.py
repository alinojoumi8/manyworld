"""Typed canonical hashing for the World OS hash-contract-v1 boundary."""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import struct
import unicodedata
from pathlib import Path
from typing import Any, Iterable

from engine.payloads import unpack_payload
from engine.migrations.v031_education import TABLES as EDUCATION_TABLES
from engine.migrations.v032_production_network import TABLES as PRODUCTION_TABLES
from engine.migrations.v033_housing_construction import TABLES as HOUSING_TABLES


CONTRACT_PATH = Path(__file__).with_name("hash-contract-v1.json")
V2_CONTRACT_PATH = Path(__file__).with_name("hash-contract-v2.json")
V3_CONTRACT_PATH = Path(__file__).with_name("hash-contract-v3.json")
V4_CONTRACT_PATH = Path(__file__).with_name("hash-contract-v4.json")
V5_CONTRACT_PATH = Path(__file__).with_name("hash-contract-v5.json")
V6_CONTRACT_PATH = Path(__file__).with_name("hash-contract-v6.json")
CURRENT_CONTRACT_PATH = Path(__file__).with_name("hash-contract-v7.json")
CONSTITUTIONAL_CONTRACT_PATH = Path(__file__).with_name("hash-contract-v11.json")
CONSTITUTIONAL_TABLES = frozenset({"rule_revisions"})
FRONTIER_CONTRACT_PATH = Path(__file__).with_name("hash-contract-v10.json")
FRONTIER_TABLES = {"frontier_sites", "frontier_settlements", "frontier_residences", "frontier_tasks", "frontier_votes", "frontier_history"}
URBAN_CONTRACT_PATH = Path(__file__).with_name("hash-contract-v9.json")
URBAN_TABLES = {"urban_parcels", "urban_construction_projects", "urban_construction_receipts", "urban_projection_history"}
POPULATION_CONTRACT_PATH = Path(__file__).with_name("hash-contract-v8.json")
EDUCATION_CONTRACT_PATH = Path(__file__).with_name("hash-contract-v12.json")
PRODUCTION_CONTRACT_PATH = Path(__file__).with_name("hash-contract-v13.json")
HOUSING_CONTRACT_PATH = Path(__file__).with_name("hash-contract-v14.json")
FTS5_MEMORY_INDEX_TABLES = frozenset({
    "memories_fts",
    "memories_fts_config",
    "memories_fts_data",
    "memories_fts_docsize",
    "memories_fts_idx",
    "memories_fts_state",
})


class HashContractError(RuntimeError):
    """Raised when storage no longer matches the frozen hash classification."""


def load_hash_contract(path: str | Path | None = None) -> dict:
    contract_path = Path(path) if path is not None else CONTRACT_PATH
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    if contract.get("id") not in {f"hash-contract-v{version}" for version in range(1, 15)}:
        raise HashContractError("unsupported hash contract")
    return contract


def _contract_for_database(database: Any) -> dict:
    """Select by recorded semantics, including the unregistered population draft."""
    connection = _connection(database)
    try:
        row = connection.execute(
            "SELECT config_json FROM run_meta WHERE id=1").fetchone()
        config = json.loads(str(row[0])) if row is not None else {}
        semantics = int(config.get("engine_semantics_version", 0))
    except (sqlite3.Error, TypeError, ValueError, json.JSONDecodeError):
        semantics = 0
        config = {}
    if semantics >= 24:
        return load_hash_contract(HOUSING_CONTRACT_PATH)
    if semantics >= 23:
        return load_hash_contract(PRODUCTION_CONTRACT_PATH)
    if semantics == 22:
        return load_hash_contract(EDUCATION_CONTRACT_PATH)
    has_rule_revisions = False
    try:
        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='rule_revisions'"
        ).fetchone() is not None:
            has_rule_revisions = (
                connection.execute("SELECT 1 FROM rule_revisions LIMIT 1").fetchone()
                is not None
            )
    except sqlite3.Error:
        has_rule_revisions = False
    if has_rule_revisions or bool((config.get("political_model") or {}).get("constitutional_sandbox")):
        return load_hash_contract(CONSTITUTIONAL_CONTRACT_PATH)
    if semantics >= 13 and config.get("urban_development", {}).get("enabled"):
        return load_hash_contract(URBAN_CONTRACT_PATH)
    return load_hash_contract(CURRENT_CONTRACT_PATH if semantics >= 20 else
                              V6_CONTRACT_PATH if semantics >= 19 else
                              V5_CONTRACT_PATH if semantics >= 18 else
                              V4_CONTRACT_PATH if semantics >= 17 else
                              V3_CONTRACT_PATH if semantics >= 15 else
                              V2_CONTRACT_PATH if semantics >= 9 else CONTRACT_PATH)


def _connection(database: Any) -> sqlite3.Connection:
    connection = getattr(database, "conn", database)
    if not isinstance(connection, sqlite3.Connection):
        raise TypeError("database must be a sqlite3 connection or Store")
    return connection


def _quote(identifier: str) -> str:
    return '"' + str(identifier).replace('"', '""') + '"'


def _tables(connection: sqlite3.Connection) -> list[str]:
    return [
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]


def schema_inventory(database: Any) -> list[dict]:
    """Describe every table/column including declared key ordinals."""
    connection = _connection(database)
    inventory = []
    for table in _tables(connection):
        columns = []
        for row in connection.execute(f"PRAGMA table_info({_quote(table)})"):
            columns.append({
                "name": str(row[1]),
                "type": str(row[2] or "").upper(),
                "not_null": int(row[3]),
                "default": None if row[4] is None else str(row[4]),
                "primary_key_ordinal": int(row[5]),
            })
        inventory.append({"table": table, "columns": columns})
    return inventory


def schema_inventory_sha256(database: Any) -> str:
    payload = json.dumps(
        schema_inventory(database), sort_keys=True, separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _contract_inventory(connection: sqlite3.Connection, contract: dict) -> list[dict]:
    """Return the schema surface governed by one versioned contract.

    Additive tables exist in newly opened historical databases. Preserve each
    older contract's inventory, accepting only explicitly named extensions.
    """
    inventory = schema_inventory(connection)
    extension_tables, extension_columns = _compatible_extensions(contract)
    compatible = []
    for item in inventory:
        table = str(item["table"])
        if table in extension_tables:
            continue
        removed = extension_columns.get(table, set())
        compatible.append({
            "table": table,
            "columns": [
                column for column in item["columns"]
                if str(column["name"]) not in removed
            ],
        })
    return compatible


def _compatible_extensions(contract: dict) -> tuple[set[str], dict[str, set[str]]]:
    if contract.get("id") == "hash-contract-v14":
        return set(FTS5_MEMORY_INDEX_TABLES), {}
    if contract.get("id") == "hash-contract-v13":
        return set(FTS5_MEMORY_INDEX_TABLES) | HOUSING_TABLES, {}
    if contract.get("id") == "hash-contract-v12":
        # V12 explicitly classifies every maintained authoritative table,
        # including the previously optional urban/frontier/constitutional ones.
        return set(FTS5_MEMORY_INDEX_TABLES) | PRODUCTION_TABLES | HOUSING_TABLES, {}
    if contract.get("id") == "hash-contract-v11":
        tables, columns = _compatible_extensions(load_hash_contract(CURRENT_CONTRACT_PATH))
        return tables - CONSTITUTIONAL_TABLES, columns
    if contract.get("id") == "hash-contract-v10":
        tables, columns = _compatible_extensions(load_hash_contract(V2_CONTRACT_PATH))
        return (
            (tables - FRONTIER_TABLES) | FTS5_MEMORY_INDEX_TABLES | CONSTITUTIONAL_TABLES,
            {key: names - ({"created_tick"} if key == "regions" else set()) for key, names in columns.items()},
        )
    tables, columns = _legacy_compatible_extensions(contract)
    columns.setdefault("regions", set()).add("created_tick")
    return tables | FRONTIER_TABLES | FTS5_MEMORY_INDEX_TABLES | CONSTITUTIONAL_TABLES | EDUCATION_TABLES | PRODUCTION_TABLES | HOUSING_TABLES, columns


def _legacy_compatible_extensions(contract: dict) -> tuple[set[str], dict[str, set[str]]]:
    if contract.get("id") == "hash-contract-v8":
        return set(URBAN_TABLES), {}
    if contract.get("id") == "hash-contract-v9":
        tables, columns = _compatible_extensions(load_hash_contract(CURRENT_CONTRACT_PATH))
        return tables - URBAN_TABLES, columns
    if (contract.get("id"), int(contract.get("schema_version", 0))) not in {
            ("hash-contract-v1", 12), ("hash-contract-v2", 20), ("hash-contract-v3", 21),
            ("hash-contract-v4", 22), ("hash-contract-v5", 23), ("hash-contract-v6", 24),
            ("hash-contract-v7", 25)}:
        return set(), {}
    current = load_hash_contract(POPULATION_CONTRACT_PATH)
    tables = set(map(str, current.get("extension_tables", [])))
    columns = {str(table): set(map(str, names)) for table, names in current.get("extension_columns", {}).items()}
    previous_paths = {"hash-contract-v2": V2_CONTRACT_PATH, "hash-contract-v3": V3_CONTRACT_PATH,
                      "hash-contract-v4": V4_CONTRACT_PATH, "hash-contract-v5": V5_CONTRACT_PATH,
                      "hash-contract-v6": V6_CONTRACT_PATH,
                      "hash-contract-v7": CURRENT_CONTRACT_PATH}
    if contract["id"] in previous_paths:
        previous = load_hash_contract(previous_paths[contract["id"]])
        tables -= set(previous.get("extension_tables", []))
        columns = {table: names - set(previous.get("extension_columns", {}).get(table, []))
                   for table, names in columns.items()}
    return tables | URBAN_TABLES, columns


def _inventory_sha256(inventory: list[dict]) -> str:
    payload = json.dumps(
        inventory, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def verify_hash_contract(database: Any, contract: dict | None = None) -> dict:
    """Fail closed when any table or column is not covered by the manifest."""
    contract = contract or _contract_for_database(database)
    if (contract.get("id") == "hash-contract-v8"
            and contract != load_hash_contract(POPULATION_CONTRACT_PATH)):
        raise HashContractError("hash-contract-v8 definitions must match the maintained population contract")
    classified = {
        classification: set(map(str, contract[f"{classification}_tables"]))
        for classification in ("authoritative", "derived", "excluded")
    }
    overlaps = (
        (classified["authoritative"] & classified["derived"])
        | (classified["authoritative"] & classified["excluded"])
        | (classified["derived"] & classified["excluded"])
    )
    if overlaps:
        raise HashContractError(
            "hash contract classifies tables more than once: " + ",".join(sorted(overlaps)))
    connection = _connection(database)
    required = _contract_for_database(connection)["id"]
    if required == "hash-contract-v14" and contract != load_hash_contract(HOUSING_CONTRACT_PATH):
        raise HashContractError("Semantics 24 requires hash-contract-v14; housing history cannot be omitted")
    if required == "hash-contract-v13" and contract != load_hash_contract(PRODUCTION_CONTRACT_PATH):
        raise HashContractError("Semantics 23 requires hash-contract-v13; production history cannot be omitted")
    if required == "hash-contract-v12" and contract != load_hash_contract(EDUCATION_CONTRACT_PATH):
        raise HashContractError("Semantics 22 requires hash-contract-v12; education history cannot be omitted")
    if required == "hash-contract-v11" and contract != load_hash_contract(CONSTITUTIONAL_CONTRACT_PATH):
        raise HashContractError("Constitutional rule_revisions require hash-contract-v11")
    if required == "hash-contract-v10" and contract != load_hash_contract(FRONTIER_CONTRACT_PATH):
        raise HashContractError("Frontier geography requires hash-contract-v10")
    if required == "hash-contract-v9" and contract != load_hash_contract(URBAN_CONTRACT_PATH):
        raise HashContractError("Urban development requires hash-contract-v9")
    if required == "hash-contract-v8" and contract.get("id") != required:
        raise HashContractError("Semantics 21 requires hash-contract-v8; population history cannot be omitted")
    if required == "hash-contract-v7" and contract.get("id") != required:
        raise HashContractError("Semantics 20 requires hash-contract-v7; asset succession cannot be omitted")
    if required == "hash-contract-v6" and contract.get("id") != required:
        raise HashContractError("Semantics 19 requires hash-contract-v6; estate receipts cannot be omitted")
    if required == "hash-contract-v5" and contract.get("id") != required:
        raise HashContractError("Semantics 18 requires hash-contract-v5; time and earned wages cannot be omitted")
    if required == "hash-contract-v4" and contract.get("id") != required:
        raise HashContractError("Semantics 17 requires hash-contract-v4; household decisions cannot be omitted")
    if (_contract_for_database(connection)["id"] == "hash-contract-v3"
            and contract.get("id") != "hash-contract-v3"):
        raise HashContractError("Semantics 15 requires hash-contract-v3; household state cannot be omitted")
    discovered = set(_tables(connection))
    declared = set().union(*classified.values())
    allowed_extensions, _ = _compatible_extensions(contract)
    for table in sorted((discovered - declared) & URBAN_TABLES):
        if connection.execute(f"SELECT 1 FROM {_quote(table)} LIMIT 1").fetchone() is not None:
            raise HashContractError("populated urban construction requires hash-contract-v9")
    for table in sorted((discovered - declared) & FRONTIER_TABLES):
        if connection.execute(f"SELECT 1 FROM {_quote(table)} LIMIT 1").fetchone() is not None:
            raise HashContractError("populated frontier geography requires hash-contract-v10")
    for table in sorted((discovered - declared) & CONSTITUTIONAL_TABLES):
        if connection.execute(f"SELECT 1 FROM {_quote(table)} LIMIT 1").fetchone() is not None:
            raise HashContractError("populated constitutional rule_revisions requires hash-contract-v11")
    if contract.get("id") not in {"hash-contract-v10", "hash-contract-v12", "hash-contract-v13", "hash-contract-v14"} and "created_tick" in {r[1] for r in connection.execute("PRAGMA table_info(regions)")}:
        if connection.execute("SELECT 1 FROM regions WHERE created_tick<>0 LIMIT 1").fetchone():
            raise HashContractError("prospective region history requires hash-contract-v10")
    household_tables = set(load_hash_contract(V3_CONTRACT_PATH)["household_tables"])
    for table in sorted((discovered - declared) & household_tables):
        if connection.execute(f"SELECT 1 FROM {_quote(table)} LIMIT 1").fetchone() is not None:
            raise HashContractError("populated household state requires hash-contract-v3")
    decision_tables = set(load_hash_contract(CURRENT_CONTRACT_PATH)["household_decision_tables"])
    for table in sorted((discovered - declared) & decision_tables):
        if connection.execute(f"SELECT 1 FROM {_quote(table)} LIMIT 1").fetchone() is not None:
            raise HashContractError("populated household decisions require hash-contract-v4")
    time_tables = set(load_hash_contract(CURRENT_CONTRACT_PATH)["daily_time_tables"])
    for table in sorted((discovered - declared) & time_tables):
        if connection.execute(f"SELECT 1 FROM {_quote(table)} LIMIT 1").fetchone() is not None:
            raise HashContractError("populated daily time and wages require hash-contract-v5")
    estate_tables = set(load_hash_contract(CURRENT_CONTRACT_PATH)["estate_cash_tables"])
    for table in sorted((discovered - declared) & estate_tables):
        if connection.execute(f"SELECT 1 FROM {_quote(table)} LIMIT 1").fetchone() is not None:
            raise HashContractError("populated estate receipts require hash-contract-v6")
    succession_tables = set(load_hash_contract(CURRENT_CONTRACT_PATH)["asset_succession_tables"])
    for table in sorted((discovered - declared) & succession_tables):
        if connection.execute(f"SELECT 1 FROM {_quote(table)} LIMIT 1").fetchone() is not None:
            raise HashContractError("populated asset succession requires hash-contract-v7")
    population_tables = set(load_hash_contract(POPULATION_CONTRACT_PATH)["population_tables"])
    for table in sorted((discovered - declared) & population_tables):
        if connection.execute(f"SELECT 1 FROM {_quote(table)} LIMIT 1").fetchone() is not None:
            raise HashContractError("populated population history requires hash-contract-v8")
    for table in sorted((discovered - declared) & EDUCATION_TABLES):
        if connection.execute(f"SELECT 1 FROM {_quote(table)} LIMIT 1").fetchone() is not None:
            raise HashContractError("populated education history requires hash-contract-v12")
    for table in sorted((discovered - declared) & PRODUCTION_TABLES):
        if connection.execute(f"SELECT 1 FROM {_quote(table)} LIMIT 1").fetchone() is not None:
            raise HashContractError("populated physical production history requires hash-contract-v13")
    if contract.get("id") != "hash-contract-v14":
        for table in sorted(discovered & HOUSING_TABLES):
            if connection.execute(f"SELECT 1 FROM {_quote(table)} LIMIT 1").fetchone() is not None:
                raise HashContractError("populated housing history requires hash-contract-v14")
    missing = sorted(discovered - declared - allowed_extensions)
    stale = sorted(declared - discovered)
    if missing:
        raise HashContractError("unclassified storage tables: " + ",".join(missing))
    if stale:
        raise HashContractError("hash contract tables are absent: " + ",".join(stale))
    contract_inventory = _contract_inventory(connection, contract)
    inventory_hash = _inventory_sha256(contract_inventory)
    if inventory_hash != str(contract.get("schema_inventory_sha256")):
        raise HashContractError(
            "unclassified storage column or schema change: " + inventory_hash)
    inventory = {item["table"]: item for item in contract_inventory}
    for table, columns in contract.get("excluded_columns", {}).items():
        discovered_columns = {item["name"] for item in inventory[str(table)]["columns"]}
        unknown = sorted(set(map(str, columns)) - discovered_columns)
        if unknown:
            raise HashContractError(
                f"excluded columns absent from {table}: " + ",".join(unknown))
    return {
        "contract_id": str(contract["id"]),
        "schema_inventory_sha256": inventory_hash,
        "tables": {key: sorted(value) for key, value in classified.items()},
    }


def _typed_json(value: Any) -> Any:
    if value is None:
        return ["null"]
    if isinstance(value, bool):
        return ["bool", value]
    if isinstance(value, int):
        return ["integer", str(value)]
    if isinstance(value, float):
        if not math.isfinite(value):
            raise HashContractError("non-finite float cannot be canonicalized")
        return ["float", value.hex()]
    if isinstance(value, str):
        return ["text", unicodedata.normalize("NFC", value)]
    if isinstance(value, list):
        return ["array", [_typed_json(item) for item in value]]
    if isinstance(value, dict):
        return [
            "object",
            [[unicodedata.normalize("NFC", str(key)), _typed_json(value[key])]
             for key in sorted(value, key=str)],
        ]
    raise HashContractError(f"unsupported JSON value type: {type(value).__name__}")


def canonical_value(value: Any, *, parse_json: bool = False) -> bytes:
    value = unpack_payload(value)
    if parse_json and value is not None:
        if not isinstance(value, str):
            raise HashContractError("declared JSON column contains non-text data")
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise HashContractError("declared JSON column contains invalid JSON") from exc
        typed = ["json", _typed_json(value)]
    elif value is None:
        typed = ["null"]
    elif isinstance(value, int):
        typed = ["integer", str(value)]
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise HashContractError("non-finite float cannot be canonicalized")
        typed = ["float", value.hex()]
    elif isinstance(value, (bytes, bytearray, memoryview)):
        typed = ["blob", bytes(value).hex()]
    elif isinstance(value, str):
        typed = ["text", unicodedata.normalize("NFC", value)]
    else:
        raise HashContractError(f"unsupported SQLite value type: {type(value).__name__}")
    return json.dumps(
        typed, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")


def _json_columns(contract: dict) -> set[str]:
    return set(map(str, contract.get("json_columns", [])))


def _is_json_column(table: str, column: str, contract: dict) -> bool:
    return (
        any(column.endswith(str(suffix)) for suffix in contract.get("json_suffixes", []))
        or f"{table}.{column}" in _json_columns(contract)
    )


def _length_prefix(value: bytes) -> bytes:
    return struct.pack(">Q", len(value)) + value


def _included_columns(
    table: str, inventory: dict, contract: dict,
) -> tuple[list[str], list[str]]:
    excluded = set(map(str, contract.get("excluded_columns", {}).get(table, [])))
    columns = [
        str(column["name"]) for column in inventory["columns"]
        if str(column["name"]) not in excluded
    ]
    primary_key = [
        str(column["name"])
        for column in sorted(
            inventory["columns"], key=lambda item: int(item["primary_key_ordinal"]) or 10_000)
        if int(column["primary_key_ordinal"]) > 0
        and str(column["name"]) in columns
    ]
    return columns, primary_key or columns


def contract_row_filter(table: str, contract: dict) -> str:
    """Keep the new additive migration outside older frozen hash contracts."""
    if table == "schema_migrations" and contract.get("id") != "hash-contract-v14":
        return " WHERE version<>33" if contract.get("id") == "hash-contract-v13" else " WHERE version NOT IN (32,33)"
    return ""


def table_digest(
    database: Any, table: str, *, contract: dict | None = None,
) -> dict:
    connection = _connection(database)
    contract = contract or _contract_for_database(connection)
    verify_hash_contract(connection, contract)
    classification = next(
        (name for name in ("authoritative", "derived", "excluded")
         if table in contract[f"{name}_tables"]),
        None,
    )
    if classification is None:
        raise HashContractError(f"table is unclassified: {table}")
    inventory = next(
        item for item in _contract_inventory(connection, contract)
        if item["table"] == table)
    columns, row_order = _included_columns(table, inventory, contract)
    digest = hashlib.sha256()
    header = json.dumps(
        {"table": table, "columns": columns, "row_order": row_order},
        sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    digest.update(_length_prefix(header))
    select = ",".join(_quote(column) for column in columns)
    ordering = ",".join(_quote(column) for column in row_order)
    rows = connection.execute(
        f"SELECT {select} FROM {_quote(table)}{contract_row_filter(table, contract)} ORDER BY {ordering}")
    row_count = 0
    for row in rows:
        encoded = bytearray()
        for index, column in enumerate(columns):
            encoded.extend(_length_prefix(canonical_value(
                row[index], parse_json=_is_json_column(table, column, contract))))
        digest.update(_length_prefix(bytes(encoded)))
        row_count += 1
    return {
        "table": table,
        "classification": classification,
        "columns": columns,
        "row_order": row_order,
        "row_count": row_count,
        "sha256": digest.hexdigest(),
    }


def canonical_hashes(database: Any, contract: dict | None = None) -> dict:
    connection = _connection(database)
    contract = contract or _contract_for_database(connection)
    verification = verify_hash_contract(connection, contract)
    table_results = {}
    aggregate_results = {}
    for classification in ("authoritative", "derived"):
        aggregate = hashlib.sha256()
        for table in sorted(contract[f"{classification}_tables"]):
            result = table_digest(connection, table, contract=contract)
            table_results[table] = result
            aggregate.update(_length_prefix(table.encode("utf-8")))
            aggregate.update(bytes.fromhex(result["sha256"]))
        aggregate_results[classification] = aggregate.hexdigest()
    return {
        "contract_id": contract["id"],
        "schema_inventory_sha256": verification["schema_inventory_sha256"],
        "authoritative_sha256": aggregate_results["authoritative"],
        "derived_sha256": aggregate_results["derived"],
        "tables": table_results,
    }


def canonical_projection_hash(envelope: Any) -> str:
    payload = json.dumps(
        _typed_json(envelope), sort_keys=True, separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def classified_tables(
    contract: dict, classifications: Iterable[str] = ("authoritative", "derived"),
) -> list[str]:
    return sorted({
        str(table)
        for classification in classifications
        for table in contract[f"{classification}_tables"]
    })
