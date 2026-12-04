"""Read-only DuckDB / Parquet analytics helpers over SQLite run artifacts.

Attaches SQLite run databases strictly read-only via DuckDB's SQLite extension
(``ATTACH ... (TYPE sqlite, READ_ONLY)``) so researchers and operators can run
vectorized analytical rollups or export compact Parquet datasets without
duplicating or mutating ``.db`` run files.
"""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Mapping


_ALIAS_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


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


def _validate_alias(alias: str) -> str:
    if not _ALIAS_RE.match(alias):
        raise ValueError(f"invalid DuckDB attachment alias: {alias!r}")
    return alias


def open_readonly_duckdb(run_dbs: Mapping[str, str | Path]):
    """Open an in-memory DuckDB connection with SQLite runs attached READ_ONLY."""
    if not run_dbs:
        raise ValueError("run_dbs must contain at least one alias -> path entry")
    duckdb = _import_duckdb()
    conn = duckdb.connect(":memory:")
    try:
        for alias, raw_path in run_dbs.items():
            safe_alias = _validate_alias(str(alias))
            resolved = Path(raw_path).resolve()
            if not resolved.is_file():
                raise FileNotFoundError(f"run database not found: {resolved}")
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

    conn = open_readonly_duckdb({"run": resolved_db})
    try:
        meta_row = conn.execute(
            'SELECT run_id, tick, status, schema_version FROM "run".run_meta WHERE id = 1'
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
                "GROUP BY tick, phase, kind "
                "ORDER BY tick, phase, kind"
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
    conn = open_readonly_duckdb({"base": base_db, "branch": branch_db})
    try:
        # Fetch each attached SQLite catalog's latest metric per (tick, name)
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
