"""Additive SQLite FTS5 full-text search index over `memories.text`.

Uses watermark-tracked incremental synchronization (`memories_fts_state`) so
high-throughput memory writes incur zero per-row FTS5 tokenization overhead
during simulation ticks, while every FTS5 query synchronizes all new rows
(or rebuilds on delete/text edit) deterministically before running BM25.
"""
NAME = "memories_fts5"

FTS5_MEMORY_INDEX_TABLES = frozenset({
    "memories_fts",
    "memories_fts_config",
    "memories_fts_data",
    "memories_fts_docsize",
    "memories_fts_idx",
    "memories_fts_state",
})

SQL = r"""
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    text,
    content='memories',
    content_rowid='id',
    tokenize='unicode61'
);
CREATE TABLE IF NOT EXISTS memories_fts_state (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    max_synced_id INTEGER NOT NULL DEFAULT 0,
    dirty         INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO memories_fts_state (id, max_synced_id, dirty) VALUES (1, 0, 0);
CREATE TRIGGER IF NOT EXISTS trg_memories_fts_ad
AFTER DELETE ON memories BEGIN
    UPDATE memories_fts_state SET dirty = 1 WHERE id = 1;
END;
CREATE TRIGGER IF NOT EXISTS trg_memories_fts_au
AFTER UPDATE OF id, text ON memories BEGIN
    UPDATE memories_fts_state SET dirty = 1 WHERE id = 1;
END;
CREATE TRIGGER IF NOT EXISTS trg_memories_fts_ai_gap
AFTER INSERT ON memories
WHEN NEW.id <= (SELECT max_synced_id FROM memories_fts_state WHERE id = 1)
BEGIN
    UPDATE memories_fts_state SET dirty = 1 WHERE id = 1;
END;
INSERT INTO memories_fts(memories_fts) VALUES('rebuild');
UPDATE memories_fts_state
SET max_synced_id = COALESCE((SELECT MAX(id) FROM memories), 0),
    dirty = 0
WHERE id = 1;
"""


def verify(conn) -> None:
    for table in ("memories_fts", "memories_fts_state"):
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone():
            raise RuntimeError(f"missing {table} table")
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
