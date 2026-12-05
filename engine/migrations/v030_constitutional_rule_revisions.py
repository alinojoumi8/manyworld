"""Schema 30: Immutable constitutional rule_revisions ledger for endogenous institutional evolution."""
from __future__ import annotations

NAME = "constitutional_rule_revisions"

SQL = r"""
CREATE TABLE IF NOT EXISTS rule_revisions (
    id                        INTEGER PRIMARY KEY,
    revision_key              TEXT NOT NULL UNIQUE,
    pack_name                 TEXT NOT NULL,
    rule_key                  TEXT NOT NULL,
    bill_id                   INTEGER REFERENCES bills(id),
    policy_rule_id            INTEGER REFERENCES policy_rules(id),
    previous_value_json       TEXT,
    new_value_json            TEXT NOT NULL,
    enacted_tick              INTEGER NOT NULL CHECK(enacted_tick >= 0),
    effective_lag_ticks       INTEGER NOT NULL CHECK(effective_lag_ticks >= 1),
    effective_tick            INTEGER NOT NULL CHECK(effective_tick = enacted_tick + effective_lag_ticks),
    applied_tick              INTEGER CHECK(applied_tick IS NULL OR applied_tick >= effective_tick),
    status                    TEXT NOT NULL CHECK(status IN ('pending','active','superseded','rejected')),
    conservation_checked      INTEGER NOT NULL CHECK(conservation_checked = 1),
    bounds_checked            INTEGER NOT NULL CHECK(bounds_checked = 1),
    enacting_action_type      TEXT NOT NULL,
    enacted_by_agent_id       INTEGER REFERENCES agents(id),
    introduced_event_id       INTEGER REFERENCES events(id),
    vote_event_id             INTEGER REFERENCES events(id),
    enacted_event_id          INTEGER REFERENCES events(id),
    applied_event_id          INTEGER REFERENCES events(id),
    lobbying_message_ids_json TEXT NOT NULL DEFAULT '[]',
    revision_sha256           TEXT NOT NULL CHECK(length(revision_sha256) = 64),
    metadata_json             TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS ix_rule_revisions_key_status
    ON rule_revisions(rule_key, status, effective_tick);
CREATE INDEX IF NOT EXISTS ix_rule_revisions_bill
    ON rule_revisions(bill_id);
CREATE INDEX IF NOT EXISTS ix_rule_revisions_effective
    ON rule_revisions(status, effective_tick, id);
"""


def verify(conn) -> None:
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='rule_revisions'"
    ).fetchone():
        raise RuntimeError("missing rule_revisions table")
    for idx in (
        "ix_rule_revisions_key_status",
        "ix_rule_revisions_bill",
        "ix_rule_revisions_effective",
    ):
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (idx,)
        ).fetchone():
            raise RuntimeError(f"missing {idx} index")
