"""Additive SQLite FTS5 full-text search index over `memories.text`.

Uses watermark-tracked incremental synchronization (`memories_fts_state`) so
high-throughput memory writes incur zero per-row FTS5 tokenization overhead
during simulation ticks, while every FTS5 query synchronizes all new rows
(or rebuilds on delete/text edit) deterministically before running BM25.

On SQLite builds compiled without `ENABLE_FTS5`, the migration degrades safely
to creating only `memories_fts_state` (`dirty=1`) so fresh runs and upgrades
with recall disabled (or deterministic fallback recall) continue working.
"""
from __future__ import annotations

import sqlite3

NAME = "memories_fts5"

FTS5_MEMORY_INDEX_TABLES = frozenset({
    "memories_fts",
    "memories_fts_config",
    "memories_fts_data",
    "memories_fts_docsize",
    "memories_fts_idx",
    "memories_fts_state",
})

_STATE_SQL = r"""
CREATE TABLE IF NOT EXISTS memories_fts_state (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    max_synced_id INTEGER NOT NULL DEFAULT 0,
    dirty         INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO memories_fts_state (id, max_synced_id, dirty) VALUES (1, 0, 0);
"""

_FTS5_STATEMENTS = (
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
        text,
        content='memories',
        content_rowid='id',
        tokenize='unicode61'
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_memories_fts_ad
    AFTER DELETE ON memories BEGIN
        UPDATE memories_fts_state SET dirty = 1 WHERE id = 1;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_memories_fts_au
    AFTER UPDATE OF id, text ON memories BEGIN
        UPDATE memories_fts_state SET dirty = 1 WHERE id = 1;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_memories_fts_ai_gap
    AFTER INSERT ON memories
    WHEN NEW.id <= (SELECT max_synced_id FROM memories_fts_state WHERE id = 1)
    BEGIN
        UPDATE memories_fts_state SET dirty = 1 WHERE id = 1;
    END
    """,
    "INSERT INTO memories_fts(memories_fts) VALUES('rebuild')",
    """
    UPDATE memories_fts_state
    SET max_synced_id = COALESCE((SELECT MAX(id) FROM memories), 0),
        dirty = 0
    WHERE id = 1
    """,
)

# Canonical SQL string hashed for immutable schema_migrations checksums.
SQL = (
    _STATE_SQL.strip()
    + "\n"
    + "\n".join(stmt.strip() + ";" for stmt in _FTS5_STATEMENTS)
    + "\n"
)


def sqlite_has_fts5(conn) -> bool:
    """Return True if the active SQLite runtime supports the FTS5 extension."""
    try:
        rows = conn.execute("PRAGMA compile_options").fetchall()
    except sqlite3.OperationalError:
        return False
    return any(str(row[0]).upper() == "ENABLE_FTS5" for row in rows)


def apply(conn) -> None:
    """Apply v029 atomically inside the caller's active transaction."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS memories_fts_state (
            id            INTEGER PRIMARY KEY CHECK (id = 1),
            max_synced_id INTEGER NOT NULL DEFAULT 0,
            dirty         INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute(
        "INSERT OR IGNORE INTO memories_fts_state (id, max_synced_id, dirty) VALUES (1, 0, 0)"
    )
    if not sqlite_has_fts5(conn):
        conn.execute(
            "UPDATE memories_fts_state SET max_synced_id = 0, dirty = 1 WHERE id = 1"
        )
        return
    for stmt in _FTS5_STATEMENTS:
        conn.execute(stmt)


def verify(conn) -> None:
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories_fts_state'"
    ).fetchone():
        raise RuntimeError("missing memories_fts_state table")
    has_fts_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories_fts'"
    ).fetchone() is not None
    if not has_fts_table:
        if sqlite_has_fts5(conn):
            state_row = conn.execute(
                "SELECT max_synced_id, dirty FROM memories_fts_state WHERE id=1"
            ).fetchone()
            # Only permit missing memories_fts when the DB was explicitly
            # migrated in degraded no-FTS5 mode (max_synced_id=0, dirty=1).
            if not (state_row and int(state_row[0]) == 0 and int(state_row[1]) == 1):
                raise RuntimeError("missing memories_fts table")
        return
    triggers = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' "
            "AND name IN ('trg_memories_fts_ad','trg_memories_fts_au','trg_memories_fts_ai_gap')"
        )
    }
    expected = {"trg_memories_fts_ad", "trg_memories_fts_au", "trg_memories_fts_ai_gap"}
    missing = sorted(expected - triggers)
    if missing:
        raise RuntimeError("missing memories_fts triggers: " + ",".join(missing))
