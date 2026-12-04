"""Read-only DuckDB / Parquet analytics helpers over SQLite run artifacts.

Attaches SQLite run databases strictly read-only via DuckDB's SQLite extension
(``ATTACH ... (TYPE sqlite, READ_ONLY)``) when safe, and transparently streams
standalone closed WAL-header SQLite databases via immutable read-only SQLite
connections (``?mode=ro&cache=private&immutable=1``) so read-only directories
and closed artifacts never get mutated or polluted with ``-wal``/``-shm``
sidecar files and never duplicate ``.db`` files on disk.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Any, Iterable, Mapping, Optional

from engine.migrations.v029_memories_fts import FTS5_MEMORY_INDEX_TABLES
from engine.store import open_read_only_connection

_ALIAS_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CHUNK_ROWS = 5000


class DuckDBUnavailableError(RuntimeError):
    """Raised when optional ``duckdb`` dependency is not installed."""


def _import_duckdb():
    try:
        import duckdb  # type: ignore[import-not-found]
    except ImportError as exc:
        raise DuckDBUnavailableError(
            "duckdb is required for research.analytics_duckdb helpers"
        ) from exc
    return duckdb


def _quote_sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _quote_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _validate_alias(alias: str) -> str:
    if not _ALIAS_RE.match(alias):
        raise ValueError(f"invalid DuckDB attachment alias: {alias!r}")
    return alias


def _is_wal_header(db_path: Path) -> bool:
    """Return True when the SQLite file header declares WAL format (bytes 18-19 == 2)."""
    with db_path.open("rb") as fh:
        header = fh.read(20)
    return len(header) >= 20 and (header[18] == 2 or header[19] == 2)


def _needs_immutable_stream(db_path: Path) -> bool:
    """Return True when direct DuckDB sqlite_scanner ATTACH would fail or leave sidecars.

    SQLite requires ``-shm``/``-wal`` sidecars to open a WAL-header database
    unless ``immutable=1`` is set, which DuckDB's sqlite_scanner does not pass.
    For standalone closed WAL-header databases (no existing sidecars) or
    read-only directories, streaming via ``open_read_only_connection(...,
    require_closed=True)`` preserves strict read-only invariance with zero
    sidecars and zero on-disk `.db` copies.
    """
    if not _is_wal_header(db_path):
        return False
    has_sidecars = any(
        Path(str(db_path) + suffix).exists() for suffix in ("-wal", "-shm")
    )
    if not has_sidecars:
        return True
    return not os.access(db_path.parent, os.W_OK)


def _sqlite_col_to_duckdb_type(declared_type: str) -> str:
    upper = (declared_type or "").strip().upper()
    if "INT" in upper:
        return "BIGINT"
    if any(tok in upper for tok in ("REAL", "FLOA", "DOUB", "NUM", "DEC")):
        return "DOUBLE"
    if "BLOB" in upper:
        return "BLOB"
    return "VARCHAR"


def _stream_immutable_sqlite_into_duckdb(
    duck_conn: Any,
    alias: str,
    db_path: Path,
    tables: Optional[Iterable[str]] = None,
) -> None:
    """Materialize requested tables into an in-memory DuckDB catalog using immutable SQLite RO."""
    duck_conn.execute(f"ATTACH ':memory:' AS {_quote_ident(alias)}")
    require_closed = not any(
        Path(str(db_path) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")
    )
    sq_conn = open_read_only_connection(str(db_path), require_closed=require_closed)
    try:
        available = {
            str(row[0])
            for row in sq_conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        if tables is None:
            target_tables = sorted(t for t in available if t not in FTS5_MEMORY_INDEX_TABLES)
        else:
            target_tables = [str(t) for t in tables if str(t) in available]

        for table in target_tables:
            col_info = sq_conn.execute(f"PRAGMA table_info({_quote_ident(table)})").fetchall()
            if not col_info:
                continue
            col_names = [str(row[1]) for row in col_info]
            col_types = [_sqlite_col_to_duckdb_type(str(row[2] or "")) for row in col_info]
            col_defs = ", ".join(
                f"{_quote_ident(cname)} {ctype}"
                for cname, ctype in zip(col_names, col_types)
            )
            duck_conn.execute(
                f"CREATE TABLE {_quote_ident(alias)}.main.{_quote_ident(table)} ({col_defs})"
            )
            select_cols = ", ".join(_quote_ident(cname) for cname in col_names)
            insert_marks = ", ".join("?" for _ in col_names)
            insert_sql = (
                f"INSERT INTO {_quote_ident(alias)}.main.{_quote_ident(table)} "
                f"VALUES ({insert_marks})"
            )
            cur = sq_conn.execute(f"SELECT {select_cols} FROM {_quote_ident(table)}")
            varchar_idxs = [i for i, ctype in enumerate(col_types) if ctype == "VARCHAR"]
            while True:
                batch = cur.fetchmany(_CHUNK_ROWS)
                if not batch:
                    break
                rows_out: list[tuple[Any, ...]] = []
                for row in batch:
                    vals = tuple(row)
                    if varchar_idxs and any(isinstance(vals[i], bytes) for i in varchar_idxs):
                        lst = list(vals)
                        for i in varchar_idxs:
                            if isinstance(lst[i], bytes):
                                lst[i] = lst[i].decode("utf-8", errors="replace")
                        vals = tuple(lst)
                    rows_out.append(vals)
                duck_conn.executemany(insert_sql, rows_out)
    finally:
        sq_conn.close()


def open_readonly_duckdb(
    run_dbs: Mapping[str, str | Path],
    *,
    tables: Optional[Iterable[str]] = None,
):
    """Open an in-memory DuckDB connection with SQLite runs attached READ_ONLY.

    Uses native ``ATTACH ... (TYPE sqlite, READ_ONLY)`` when the source file can
    be read without creating sidecars, and falls back to strictly read-only
    immutable streaming for standalone closed WAL-header databases or read-only
    directories so source artifacts stay untouched with zero ``-wal``/``-shm``
    sidecars.
    """
    if not run_dbs:
        raise ValueError("run_dbs must contain at least one alias -> path entry")
    duckdb = _import_duckdb()
    conn = duckdb.connect(":memory:")
    table_list = tuple(tables) if tables is not None else None
    try:
        for alias, raw_path in run_dbs.items():
            safe_alias = _validate_alias(str(alias))
            resolved = Path(raw_path).resolve()
            if not resolved.is_file():
                raise FileNotFoundError(f"run database not found: {resolved}")
            if _needs_immutable_stream(resolved):
                _stream_immutable_sqlite_into_duckdb(
                    conn, safe_alias, resolved, tables=table_list
                )
            else:
                conn.execute(
                    f"ATTACH {_quote_sql_literal(str(resolved))} "
                    f'AS "{safe_alias}" (TYPE sqlite, READ_ONLY)'
                )
        return conn
    except BaseException:
        conn.close()
        raise


def export_run_parquet_rollup(
    db_path: str | Path,
    output_dir: str | Path,
) -> dict[str, Any]:
    """Export compact Parquet rollups from a SQLite run without duplicating `.db`."""
    resolved_db = Path(db_path).resolve()
    out_dir = Path(output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    conn = open_readonly_duckdb(
        {"run": resolved_db},
        tables=("run_meta", "metrics", "accounts", "events"),
    )
    try:
        meta_row = conn.execute(
            'SELECT run_id, tick, status, schema_version FROM "run".main.run_meta WHERE id = 1'
        ).fetchone()
        run_id = str(meta_row[0]) if meta_row else resolved_db.stem
        tick = int(meta_row[1]) if meta_row else 0
        status = str(meta_row[2]) if meta_row else "unknown"
        schema_version = int(meta_row[3]) if meta_row else 0

        exports = {
            "macro_metrics": (
                'SELECT tick, name, value FROM "run".main.metrics ORDER BY tick, name'
            ),
            "entity_balances": (
                "SELECT owner_type, currency_code, kind, "
                "COUNT(*) AS account_count, "
                "COALESCE(SUM(balance_cents), 0) AS total_balance_cents "
                'FROM "run".main.accounts '
                "GROUP BY owner_type, currency_code, kind "
                "ORDER BY owner_type, currency_code, kind"
            ),
            "events_summary": (
                "SELECT tick, COALESCE(phase, '') AS phase, kind, "
                "COUNT(*) AS event_count, "
                "COALESCE(SUM(importance), 0.0) AS total_importance "
                'FROM "run".main.events '
                "GROUP BY tick, COALESCE(phase, ''), kind "
                "ORDER BY tick, COALESCE(phase, ''), kind"
            ),
        }

        tables: dict[str, dict[str, Any]] = {}
        for name, query in exports.items():
            parquet_path = out_dir / f"{name}.parquet"
            conn.execute(
                f"COPY ({query}) TO {_quote_sql_literal(str(parquet_path))} "
                "(FORMAT PARQUET, COMPRESSION ZSTD)"
            )
            row_count = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM read_parquet({_quote_sql_literal(str(parquet_path))})"
                ).fetchone()[0]
            )
            tables[name] = {
                "path": str(parquet_path),
                "rows": row_count,
                "bytes": parquet_path.stat().st_size,
            }

        return {
            "source_db": str(resolved_db),
            "run_id": run_id,
            "tick": tick,
            "status": status,
            "schema_version": schema_version,
            "output_dir": str(out_dir),
            "tables": tables,
        }
    finally:
        conn.close()


def compare_branches_duckdb(
    base_db: str | Path,
    branch_db: str | Path,
) -> dict[str, Any]:
    """Compare two SQLite runs in DuckDB without copying either `.db` file."""
    conn = open_readonly_duckdb(
        {"base": base_db, "branch": branch_db},
        tables=("run_meta", "metrics"),
    )
    try:
        # Fetch each attached catalog's latest metric per (tick, name)
        # independently before joining so DuckDB's CTE/subquery CSE cannot
        # conflate identically-shaped scans across two attached SQLite catalogs.
        base_rows = conn.execute(
            """
            SELECT tick, name, arg_max(value, id) AS value
            FROM "base".main.metrics
            GROUP BY tick, name
            """
        ).fetchall()
        branch_rows = conn.execute(
            """
            SELECT tick, name, arg_max(value, id) AS value
            FROM "branch".main.metrics
            GROUP BY tick, name
            """
        ).fetchall()
        base_map = {(int(t), str(n)): float(v) for t, n, v in base_rows}
        branch_map = {(int(t), str(n)): float(v) for t, n, v in branch_rows}
        rows = []
        for tick_val, name_val in sorted(set(base_map) | set(branch_map)):
            bv = base_map.get((tick_val, name_val))
            rv = branch_map.get((tick_val, name_val))
            dv = (rv - bv) if (bv is not None and rv is not None) else None
            rows.append((tick_val, name_val, bv, rv, dv))
        base_meta = conn.execute(
            'SELECT run_id, tick FROM "base".main.run_meta WHERE id = 1'
        ).fetchone()
        branch_meta = conn.execute(
            'SELECT run_id, tick FROM "branch".main.run_meta WHERE id = 1'
        ).fetchone()
        return {
            "base": {
                "run_id": str(base_meta[0]) if base_meta else "",
                "tick": int(base_meta[1]) if base_meta else 0,
            },
            "branch": {
                "run_id": str(branch_meta[0]) if branch_meta else "",
                "tick": int(branch_meta[1]) if branch_meta else 0,
            },
            "metric_deltas": [
                {
                    "tick": int(tick),
                    "name": str(name),
                    "base_value": None if bv is None else float(bv),
                    "branch_value": None if rv is None else float(rv),
                    "delta": None if dv is None else float(dv),
                }
                for tick, name, bv, rv, dv in rows
            ],
        }
    finally:
        conn.close()
