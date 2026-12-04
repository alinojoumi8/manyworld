"""Memory pipeline (TECH-SPEC §7, PRD R2).

- Observation capture: engine events touching the agent + conversation lines heard
  become verbatim `memories(kind=observation)`.
- Retrieval: Generative-Agents-style scoring —
  score = 0.5·recency_decay + 0.3·importance + 0.2·relevance (keyword/entity match),
  plus opt-in deterministic SQLite FTS5 BM25 retrieval across full memory history
  beyond the 200-row recency cutoff without per-row read-time UPDATEs.
- Nightly compression + weekly roll-up are orchestrated by the runtime (they need
  the gateway); this module owns the durable reads/writes and the scoring.
- Beliefs are numeric so narrative → behaviour is measurable.
"""
from __future__ import annotations

from contextlib import contextmanager
import heapq
import json
import math
import re
import sqlite3
from typing import Any, Optional

from engine.store import Store, load_json
from .numeric_grounding import model_grounding_active

RECENCY_HALFLIFE = 10.0   # ticks
_RECENCY_DECAY_TABLE = tuple(0.5 ** (age / RECENCY_HALFLIFE) for age in range(256))
_FTS5_TOKEN_RE = re.compile(r"[^\W_]+(?::[^\W_]+)*", re.UNICODE)
_FTS5_WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)
_FTS5_OPERATORS = frozenset({"AND", "OR", "NOT", "NEAR"})
_FTS5_MAX_QUERY_TOKENS = 16
_ENTITIES_CACHE: dict[str, frozenset[str]] = {
    "[]": frozenset(),
    '["self"]': frozenset({"self"}),
}


def _recency_decay(age: int) -> float:
    if 0 <= age < 256:
        return _RECENCY_DECAY_TABLE[age]
    return 0.5 ** (max(0, age) / RECENCY_HALFLIFE)


def _parse_entities_fast(raw: Any) -> frozenset[str]:
    if isinstance(raw, frozenset):
        return raw
    if not raw or raw == "[]":
        return frozenset()
    if isinstance(raw, str):
        cached = _ENTITIES_CACHE.get(raw)
        if cached is not None:
            return cached
        parsed = frozenset(load_json(raw, ()) or ())
        if len(_ENTITIES_CACHE) < 4096:
            _ENTITIES_CACHE[raw] = parsed
        return parsed
    return frozenset(load_json(raw, ()) or ())


def retrieval_score(*, recency_decay: float, importance: float,
                    relevance: float) -> float:
    """Return the TECH-SPEC's authoritative additive retrieval score."""
    return 0.5 * recency_decay + 0.3 * importance + 0.2 * relevance


def fts5_retrieval_score(*, recency_decay: float, importance: float,
                         relevance: float) -> float:
    """Blend recency, importance, and BM25/entity relevance for full-history recall."""
    return 0.25 * recency_decay + 0.20 * importance + 0.55 * relevance


def _extract_fts5_terms(
    query_text: Optional[str] = None,
    query_entities: Optional[list[str]] = None,
) -> list[str]:
    """Extract normalized Unicode FTS5 terms (preserving `entity:id` as phrases)."""
    parts: list[str] = []
    if query_text:
        parts.append(str(query_text))
    if query_entities:
        parts.extend(str(ent) for ent in query_entities if ent)
    if not parts:
        return []
    terms: list[str] = []
    seen: set[str] = set()
    for raw_token in _FTS5_TOKEN_RE.findall(" ".join(parts)):
        if ":" in raw_token:
            subtokens = [sub.lower() for sub in _FTS5_WORD_RE.findall(raw_token) if sub]
            if not subtokens:
                continue
            phrase = " ".join(subtokens)
            if phrase in seen:
                continue
            seen.add(phrase)
            terms.append(phrase)
        else:
            lowered = raw_token.lower()
            if len(lowered) < 2 and not lowered.isdigit():
                continue
            if raw_token.upper() in _FTS5_OPERATORS:
                continue
            if lowered in seen:
                continue
            seen.add(lowered)
            terms.append(lowered)
        if len(terms) >= _FTS5_MAX_QUERY_TOKENS:
            break
    return terms


def build_fts5_query(
    query_text: Optional[str] = None,
    query_entities: Optional[list[str]] = None,
) -> str:
    """Sanitize arbitrary text/entity tokens into a safe SQLite FTS5 MATCH expression."""
    terms = _extract_fts5_terms(query_text=query_text, query_entities=query_entities)
    return " OR ".join(f'"{term}"' for term in terms)


class Memory:
    def __init__(
        self,
        store: Store,
        config: Optional[dict] = None,
        *,
        world_state: Any = None,
    ):
        self.store = store
        self.config = config or {}
        self.world_state = world_state
        memory_cfg = self.config.get("memory") or {}
        self.fts5_enabled = bool(memory_cfg.get("fts5_enabled", False))
        self._access_batch_depth = 0
        self._pending_access_updates: dict[int, int] = {}
        self._fts5_available: Optional[bool] = None
        self._belief_cache: Optional[dict[tuple[int, str], tuple[int, float]]] = None
        self._belief_cache_agents: Optional[set[int]] = None
        self._pending_belief_updates: Optional[dict[int, tuple[float, int]]] = None
        beliefs = (config or {}).get("beliefs", {})
        self.audit_history = bool(beliefs.get("audit_history", False))
        self.enforce_reserved_ranges = bool(
            beliefs.get("enforce_reserved_ranges", False))
        try:
            self.model_max_reserved_step = float(
                beliefs.get("model_max_reserved_step", 0.05))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(
                "beliefs.model_max_reserved_step must be finite and nonnegative"
            ) from exc
        if (not math.isfinite(self.model_max_reserved_step)
                or self.model_max_reserved_step < 0):
            raise ValueError(
                "beliefs.model_max_reserved_step must be finite and nonnegative")

    # ── capture ──────────────────────────────────────────────────────────────
    def observe(self, agent_id: int, tick: int, text: str, *, importance: float = 1.0,
                entities: Optional[list[str]] = None, kind: str = "observation") -> int:
        return self.store.insert(
            "memories", agent_id=agent_id, tick=tick, kind=kind, text=text,
            importance=float(importance), entities_json=json.dumps(entities or []),
            last_accessed_tick=tick, demoted=0)

    def observe_many(self, rows: list[tuple[int, int, str, str, float, str, int, int]]) -> None:
        """Bulk-insert observation tuples `(agent_id, tick, kind, text, importance, entities_json, last_accessed_tick, demoted)`."""
        if not rows:
            return
        self.store.executemany(
            "INSERT INTO memories (agent_id, tick, kind, text, importance, "
            "entities_json, last_accessed_tick, demoted) VALUES (?,?,?,?,?,?,?,?)",
            rows,
        )

    # ── batched access bookkeeping ───────────────────────────────────────────
    @contextmanager
    def batch_access_updates(self):
        """Defer `last_accessed_tick` writes during reads and flush once on exit."""
        self._access_batch_depth += 1
        succeeded = False
        try:
            yield
            succeeded = True
        finally:
            self._access_batch_depth = max(0, self._access_batch_depth - 1)
            if self._access_batch_depth == 0:
                if succeeded:
                    self.flush_access_updates()
                else:
                    self._pending_access_updates.clear()

    def flush_access_updates(self) -> int:
        """Persist buffered `last_accessed_tick` updates in chunked bulk UPDATEs."""
        if not self._pending_access_updates:
            return 0
        pending = dict(self._pending_access_updates)
        by_tick: dict[int, list[int]] = {}
        for mem_id, access_tick in pending.items():
            by_tick.setdefault(int(access_tick), []).append(int(mem_id))
        updated = 0
        with self.store.savepoint("memory_access_batch"):
            for access_tick, ids in by_tick.items():
                ids.sort()
                for start in range(0, len(ids), 500):
                    chunk = ids[start:start + 500]
                    marks = ",".join("?" for _ in chunk)
                    self.store.execute(
                        f"UPDATE memories SET last_accessed_tick=? WHERE id IN ({marks})",
                        (access_tick, *chunk),
                    )
                    updated += len(chunk)
        self._pending_access_updates.clear()
        return updated

    def _has_fts5(self) -> bool:
        if self._fts5_available is None:
            self._fts5_available = self.store.query_one(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories_fts'"
            ) is not None
        return self._fts5_available

    def sync_fts5(self) -> int:
        """Synchronize watermark-tracked `memories_fts` with all new/edited `memories` rows."""
        if not self._has_fts5() or self.store.read_only:
            return 0
        state_row = self.store.query_one(
            "SELECT max_synced_id, dirty FROM memories_fts_state WHERE id=1"
        )
        if state_row is None:
            return 0
        max_synced = int(state_row["max_synced_id"] or 0)
        dirty = int(state_row["dirty"] or 0)
        max_mem = int(self.store.scalar(
            "SELECT COALESCE(MAX(id), 0) FROM memories", default=0
        ))
        if not dirty and max_mem <= max_synced:
            return 0
        with self.store.savepoint("memories_fts_sync"):
            if dirty:
                self.store.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
                synced = max_mem
            else:
                self.store.execute(
                    "INSERT INTO memories_fts(rowid, text) "
                    "SELECT id, text FROM memories WHERE id > ? ORDER BY id",
                    (max_synced,),
                )
                synced = max(0, max_mem - max_synced)
            self.store.execute(
                "UPDATE memories_fts_state SET max_synced_id=?, dirty=0 WHERE id=1",
                (max_mem,),
            )
        return synced

    def flush_belief_updates(self) -> None:
        """Write buffered belief updates to SQLite without tearing down the cache."""
        pending = self._pending_belief_updates
        if not pending:
            return
        self._pending_belief_updates = {}
        self.store.executemany(
            "UPDATE beliefs SET value=?, updated_tick=? WHERE id=?",
            [(val, utick, bid) for bid, (val, utick) in pending.items()],
        )

    @contextmanager
    def cache_beliefs(self, agent_ids: Optional[list[int]] = None):
        """Preload existing belief rows and batch SQL UPDATEs across an execution pass."""
        if self._belief_cache is not None:
            yield
            return
        cache: dict[tuple[int, str], tuple[int, float]] = {}
        if agent_ids is None:
            for bid, aid, key, val in self.store.query_tuples(
                "SELECT id, agent_id, key, value FROM beliefs"
            ):
                cache[(int(aid), str(key))] = (int(bid), float(val))
        else:
            unique_ids = sorted({int(aid) for aid in agent_ids})
            for start in range(0, len(unique_ids), 500):
                chunk = unique_ids[start:start + 500]
                marks = ",".join("?" for _ in chunk)
                for bid, aid, key, val in self.store.query_tuples(
                    f"SELECT id, agent_id, key, value FROM beliefs WHERE agent_id IN ({marks})",
                    chunk,
                ):
                    cache[(int(aid), str(key))] = (int(bid), float(val))
        self._belief_cache = cache
        self._belief_cache_agents = set(unique_ids) if agent_ids is not None else None
        self._pending_belief_updates = {}
        try:
            yield
            self.flush_belief_updates()
        finally:
            self._belief_cache = None
            self._belief_cache_agents = None
            self._pending_belief_updates = None

    def _mark_accessed(self, memory_ids: list[int], tick: int) -> None:
        if not memory_ids:
            return
        access_tick = int(tick)
        if self._access_batch_depth > 0:
            for mid in memory_ids:
                prev = self._pending_access_updates.get(mid)
                if prev is None or access_tick > prev:
                    self._pending_access_updates[mid] = access_tick
            return
        if len(memory_ids) == 1:
            self.store.update("memories", memory_ids[0], last_accessed_tick=access_tick)
            return
        ordered = sorted(set(memory_ids))
        marks = ",".join("?" for _ in ordered)
        self.store.execute(
            f"UPDATE memories SET last_accessed_tick=? WHERE id IN ({marks})",
            (access_tick, *ordered),
        )

    # ── retrieval ────────────────────────────────────────────────────────────
    def retrieve(self, agent_id: int, tick: int, k: int = 6,
                 query_entities: Optional[list[str]] = None, *,
                 query_text: Optional[str] = None,
                 use_fts5: Optional[bool] = None,
                 mark_access: bool = True,
                 texts_only: bool = False) -> list:
        agent_id = int(agent_id)
        tick = int(tick)
        fts5_active = self.fts5_enabled if use_fts5 is None else bool(use_fts5)

        ws = self.world_state
        ws_tuples = None
        if (
            ws is not None
            and ws.is_ready(tick)
            and agent_id in ws.memories_hydrated_for
        ):
            ws_tuples = ws.recent_memories_by_agent.get(agent_id, [])
            recent_rows = None
        else:
            recent_rows = self.store.query(
                "SELECT * FROM memories WHERE agent_id=? AND demoted=0 ORDER BY tick DESC LIMIT 200",
                (agent_id,))

        qset = frozenset(query_entities or ())
        qlen = len(qset)
        if not fts5_active:
            scored = []
            if ws_tuples is not None:
                r_table = _RECENCY_DECAY_TABLE
                scored_idx: list[tuple[float, int]] = []
                s_append = scored_idx.append
                if qlen:
                    for idx, (_mid, m_tick, _m_kind, _m_text, m_imp, ents) in enumerate(ws_tuples):
                        age = tick - m_tick if tick >= m_tick else 0
                        recency = r_table[age] if age < 256 else 0.5 ** (age / RECENCY_HALFLIFE)
                        imp_term = 0.3 if m_imp >= 10.0 else (0.3 * (m_imp / 10.0))
                        rel_term = (0.2 * (len(ents & qset) / qlen)) if ents else 0.0
                        s_append((-(0.5 * recency + imp_term + rel_term), idx))
                else:
                    for idx, (_mid, m_tick, _m_kind, _m_text, m_imp, _ents) in enumerate(ws_tuples):
                        age = tick - m_tick if tick >= m_tick else 0
                        recency = r_table[age] if age < 256 else 0.5 ** (age / RECENCY_HALFLIFE)
                        imp_term = 0.3 if m_imp >= 10.0 else (0.3 * (m_imp / 10.0))
                        s_append((-(0.5 * recency + imp_term), idx))
                if len(scored_idx) > k * 2:
                    chosen_idx = [idx for _, idx in heapq.nsmallest(k, scored_idx)]
                else:
                    scored_idx.sort()
                    chosen_idx = [idx for _, idx in scored_idx[:k]]
                top_t = [ws_tuples[idx] for idx in chosen_idx]
                if mark_access and top_t:
                    self._mark_accessed([t[0] for t in top_t], tick)
                if texts_only:
                    return [t[3] for t in top_t]
                return [
                    {"id": t[0], "tick": t[1], "text": t[3], "kind": t[2], "importance": t[4]}
                    for t in top_t
                ]
            for r in recent_rows:
                m_tick = int(r["tick"])
                recency = _recency_decay(tick - m_tick if tick >= m_tick else 0)
                m_imp = float(r["importance"])
                importance = 1.0 if m_imp >= 10.0 else (m_imp / 10.0)
                if qlen:
                    ents = _parse_entities_fast(r["entities_json"])
                    relevance = (len(ents & qset) / qlen) if ents else 0.0
                else:
                    relevance = 0.0
                score = retrieval_score(
                    recency_decay=recency,
                    importance=importance,
                    relevance=relevance,
                )
                scored.append((score, r))
            scored.sort(key=lambda t: -t[0])
            top = scored[:k]
            if mark_access and top:
                self._mark_accessed([int(r["id"]) for _, r in top], tick)
            if texts_only:
                return [r["text"] for _, r in top]
            return [{"id": int(r["id"]), "tick": int(r["tick"]), "text": r["text"],
                     "kind": r["kind"], "importance": float(r["importance"])} for _, r in top]

        # FTS5 BM25 retrieval: combine full-history FTS5 hits (beyond 200 rows)
        # with the recent 200-row candidate window deterministically.
        candidates: dict[int, tuple[int, int, str, str, float, frozenset[str]]] = {}
        if ws_tuples is not None:
            for item in ws_tuples:
                candidates[item[0]] = item
        else:
            for r in recent_rows:
                mid = int(r["id"])
                candidates[mid] = (
                    mid,
                    int(r["tick"]),
                    str(r["kind"]),
                    str(r["text"]),
                    float(r["importance"]),
                    _parse_entities_fast(r["entities_json"]),
                )
        fts_ranks: dict[int, float] = {}
        query_terms = _extract_fts5_terms(query_text=query_text, query_entities=query_entities)
        fts_query = " OR ".join(f'"{term}"' for term in query_terms)
        if fts_query:
            fts_limit = max(64, int(k) * 10)
            read_only_fallback_min_id: Optional[int] = None
            has_fts5 = self._has_fts5()
            query_synced_fts = has_fts5
            synced_max_id: Optional[int] = None
            if not has_fts5:
                read_only_fallback_min_id = 0
            elif self.store.read_only:
                state_row = self.store.query_one(
                    "SELECT max_synced_id, dirty FROM memories_fts_state WHERE id=1"
                )
                max_synced = int(state_row["max_synced_id"] or 0) if state_row else 0
                dirty = int(state_row["dirty"] or 0) if state_row else 1
                max_mem = int(self.store.scalar(
                    "SELECT COALESCE(MAX(id), 0) FROM memories", default=0
                ))
                if dirty:
                    query_synced_fts = False
                    read_only_fallback_min_id = 0
                else:
                    synced_max_id = max_synced
                    query_synced_fts = max_synced > 0
                    if max_mem > max_synced:
                        read_only_fallback_min_id = max_synced
            else:
                self.sync_fts5()

            if query_synced_fts:
                try:
                    if synced_max_id is not None:
                        fts_rows = self.store.query(
                            "SELECT m.id, m.tick, m.kind, m.text, m.importance, m.entities_json, "
                            "bm25(memories_fts) AS fts_rank "
                            "FROM memories_fts "
                            "JOIN memories m ON m.id = memories_fts.rowid "
                            "WHERE memories_fts MATCH ? AND m.agent_id=? AND m.demoted=0 "
                            "AND m.id <= ? "
                            "ORDER BY fts_rank ASC, m.tick DESC, m.id DESC "
                            "LIMIT ?",
                            (fts_query, agent_id, synced_max_id, fts_limit),
                        )
                    else:
                        fts_rows = self.store.query(
                            "SELECT m.id, m.tick, m.kind, m.text, m.importance, m.entities_json, "
                            "bm25(memories_fts) AS fts_rank "
                            "FROM memories_fts "
                            "JOIN memories m ON m.id = memories_fts.rowid "
                            "WHERE memories_fts MATCH ? AND m.agent_id=? AND m.demoted=0 "
                            "ORDER BY fts_rank ASC, m.tick DESC, m.id DESC "
                            "LIMIT ?",
                            (fts_query, agent_id, fts_limit),
                        )
                except sqlite3.OperationalError:
                    fts_rows = []
                for r in fts_rows:
                    mid = int(r["id"])
                    if mid not in candidates:
                        candidates[mid] = (
                            mid,
                            int(r["tick"]),
                            str(r["kind"]),
                            str(r["text"]),
                            float(r["importance"]),
                            _parse_entities_fast(r["entities_json"]),
                        )
                    fts_ranks[mid] = float(r["fts_rank"])

            if read_only_fallback_min_id is not None:
                # Read-only DB has unsynced or dirty FTS rows: scan those rows
                # deterministically without mutating the read-only artifact.
                term_parts = [term.split() for term in query_terms]
                unsynced_rows = self.store.query_tuples(
                    "SELECT id, tick, kind, text, importance, entities_json "
                    "FROM memories WHERE agent_id=? AND demoted=0 AND id > ? "
                    "ORDER BY tick DESC, id DESC",
                    (agent_id, read_only_fallback_min_id),
                )
                fallback_hits: list[tuple[float, int, int, str, str, float, Any]] = []
                for mid_raw, m_tick, m_kind, m_text, m_imp, raw_ents in unsynced_rows:
                    words = [w.lower() for w in _FTS5_WORD_RE.findall(str(m_text))]
                    if not words:
                        continue
                    word_set = set(words)
                    matched = 0
                    for parts in term_parts:
                        if len(parts) == 1:
                            if parts[0] in word_set:
                                matched += 1
                        else:
                            plen = len(parts)
                            if parts[0] in word_set and any(
                                words[idx:idx + plen] == parts
                                for idx in range(len(words) - plen + 1)
                            ):
                                matched += 1
                    if matched > 0:
                        pseudo_rank = -(matched / max(1, len(term_parts)))
                        fallback_hits.append((
                            pseudo_rank, int(m_tick), int(mid_raw),
                            str(m_kind), str(m_text), float(m_imp), raw_ents,
                        ))
                fallback_hits.sort(key=lambda t: (t[0], -t[1], -t[2]))
                for pseudo_rank, m_tick, mid, m_kind, m_text, m_imp, raw_ents in fallback_hits[:fts_limit]:
                    if mid not in candidates:
                        candidates[mid] = (
                            mid, m_tick, m_kind, m_text, m_imp,
                            _parse_entities_fast(raw_ents),
                        )
                    if mid not in fts_ranks or pseudo_rank < fts_ranks[mid]:
                        fts_ranks[mid] = pseudo_rank

        best_mag = max(
            (max(0.0, -rank) for rank in fts_ranks.values()),
            default=0.0,
        )
        has_fts_hits = bool(fts_ranks)
        scored_fts = []
        for mid, (_, m_tick, m_kind, m_text, m_imp, ents) in candidates.items():
            recency = _recency_decay(tick - m_tick if tick >= m_tick else 0)
            importance = 1.0 if m_imp >= 10.0 else (m_imp / 10.0)
            entity_rel = (len(ents & qset) / qlen) if (qlen and ents) else 0.0
            if mid in fts_ranks:
                mag = max(0.0, -fts_ranks[mid])
                bm25_rel = min(1.0, mag / best_mag) if best_mag > 0.0 else 1.0
            else:
                bm25_rel = 0.0
            relevance = max(entity_rel, bm25_rel)
            score = (
                fts5_retrieval_score(
                    recency_decay=recency,
                    importance=importance,
                    relevance=relevance,
                )
                if has_fts_hits
                else retrieval_score(
                    recency_decay=recency,
                    importance=importance,
                    relevance=relevance,
                )
            )
            scored_fts.append((score, m_tick, mid, m_text, m_kind, m_imp))
        scored_fts.sort(key=lambda t: (-t[0], -t[1], -t[2]))
        top_fts = scored_fts[:k]
        if mark_access and top_fts:
            self._mark_accessed([t[2] for t in top_fts], tick)
        if texts_only:
            return [t[3] for t in top_fts]
        return [
            {"id": t[2], "tick": t[1], "text": t[3], "kind": t[4], "importance": t[5]}
            for t in top_fts
        ]

    def todays_observations(self, agent_id: int, tick: int) -> list[dict]:
        rows = self.store.query(
            "SELECT * FROM memories WHERE agent_id=? AND tick=? AND kind='observation' ORDER BY id",
            (agent_id, tick))
        return [{"text": r["text"], "importance": float(r["importance"]), "kind": r["kind"]} for r in rows]

    def write_summary(self, agent_id: int, tick: int, summary: str, importance: float) -> None:
        if not summary:
            return
        self.observe(agent_id, tick, summary, importance=importance, kind="summary")

    def weekly_rollup(self, agent_id: int, tick: int, summary: str,
                      importance: float = 1.0,
                      window_start: Optional[int] = None) -> None:
        """Persist one weekly synthesis, then demote the daily source summaries.

        `window_start` is the first tick of the roll-up window the runtime used.
        It defaults to the seven-day window so existing callers are unchanged.
        """
        if not summary:
            return
        existing = self.store.query_one(
            "SELECT id FROM memories WHERE agent_id=? AND kind='weekly_summary' AND tick=?",
            (agent_id, tick))
        if not existing:
            self.observe(agent_id, tick, summary, importance=importance, kind="weekly_summary")
        start = tick - 6 if window_start is None else int(window_start)
        cur = self.store.execute(
            "UPDATE memories SET demoted=1 WHERE agent_id=? AND kind='summary' "
            "AND tick BETWEEN ? AND ? AND demoted=0",
            (agent_id, start, tick))
        if self.world_state is not None and cur.rowcount:
            self.world_state.on_summaries_demoted(agent_id, start, tick, cur.rowcount)

    def weekly_rollup_many(
        self,
        tick: int,
        items: list[tuple[int, str, float]],
        *,
        window_start: Optional[int] = None,
    ) -> None:
        """Batch-persist weekly summaries and demote daily summaries for a cohort."""
        filtered = [(int(aid), str(summary), float(imp)) for aid, summary, imp in items if summary]
        if not filtered:
            return
        agent_ids = [aid for aid, _, _ in filtered]
        existing: set[int] = set()
        for start_i in range(0, len(agent_ids), 500):
            chunk = agent_ids[start_i:start_i + 500]
            marks = ",".join("?" for _ in chunk)
            for (aid,) in self.store.query_tuples(
                f"SELECT agent_id FROM memories WHERE agent_id IN ({marks}) "
                "AND kind='weekly_summary' AND tick=?",
                (*chunk, tick),
            ):
                existing.add(int(aid))
        to_insert = [
            (aid, tick, "weekly_summary", summary, imp, "[]", tick, 0)
            for aid, summary, imp in filtered
            if aid not in existing
        ]
        if to_insert:
            self.observe_many(to_insert)
        start = tick - 6 if window_start is None else int(window_start)
        ws = self.world_state
        for start_i in range(0, len(agent_ids), 500):
            chunk = agent_ids[start_i:start_i + 500]
            marks = ",".join("?" for _ in chunk)
            if ws is not None:
                counts_by_agent = {
                    int(aid): int(cnt)
                    for aid, cnt in self.store.query_tuples(
                        f"SELECT agent_id, COUNT(*) FROM memories "
                        f"WHERE agent_id IN ({marks}) AND kind='summary' "
                        "AND tick BETWEEN ? AND ? AND demoted=0 GROUP BY agent_id",
                        (*chunk, start, tick),
                    )
                }
            else:
                counts_by_agent = {}
            self.store.execute(
                f"UPDATE memories SET demoted=1 WHERE agent_id IN ({marks}) "
                "AND kind='summary' AND tick BETWEEN ? AND ? AND demoted=0",
                (*chunk, start, tick),
            )
            if ws is not None:
                for aid, cnt in counts_by_agent.items():
                    if cnt:
                        ws.on_summaries_demoted(aid, start, tick, cnt)

    # ── beliefs ──────────────────────────────────────────────────────────────
    def get_beliefs(self, agent_id: int, *, tick: Optional[int] = None) -> dict[str, float]:
        ws = self.world_state
        if (
            ws is not None
            and ws.valid
            and (tick is None or ws.tick == int(tick))
            and (ws.cohort_agent_ids is None or int(agent_id) in ws.cohort_agent_ids)
        ):
            return ws.agent_beliefs_copy(agent_id)
        rows = self.store.query("SELECT key, value FROM beliefs WHERE agent_id=?", (agent_id,))
        return {r["key"]: float(r["value"]) for r in rows}

    @staticmethod
    def _reserved_range(key: str) -> Optional[tuple[float, float]]:
        if key.startswith("trust:bank:"):
            return 0.0, 1.0
        if key == "sentiment":
            return -1.0, 1.0
        if key == "inflation_expectation":
            return -0.05, 0.25
        return None

    def set_belief(
        self,
        agent_id: int,
        key: str,
        value: float,
        tick: int,
        *,
        source: str = "direct",
        source_llm_call_id: Optional[int] = None,
    ) -> float:
        raw_value = float(value)
        if not math.isfinite(raw_value):
            if self.audit_history:
                self.store.log_event(
                    tick, "belief_update_rejected", {
                        "agent_id": agent_id, "key": key,
                        "raw_value": str(raw_value), "reason": "non_finite",
                        "source": source, "source_llm_call_id": source_llm_call_id,
                    }, phase="MEMORY" if source == "memory" else "EXECUTION",
                    subject_type="agent", subject_id=agent_id, importance=1.0)
            raise ValueError("belief value must be finite")

        normalized = raw_value
        reserved_bounds = self._reserved_range(key)
        bounds = reserved_bounds if self.enforce_reserved_ranges else None
        if bounds is not None:
            normalized = min(bounds[1], max(bounds[0], raw_value))

        belief_cache = self._belief_cache
        cache_eligible = (
            belief_cache is not None
            and (self._belief_cache_agents is None or int(agent_id) in self._belief_cache_agents)
        )
        cache_key = (int(agent_id), str(key))
        cached_existing = belief_cache.get(cache_key) if cache_eligible else None
        if cached_existing is not None:
            existing_id: Optional[int] = cached_existing[0]
            old_value: Optional[float] = cached_existing[1]
        else:
            existing = self.store.query_one(
                "SELECT id, value FROM beliefs WHERE agent_id=? AND key=?", (agent_id, key))
            existing_id = int(existing["id"]) if existing else None
            old_value = float(existing["value"]) if existing else None
        if (
            reserved_bounds is not None
            and self._is_model_authored(source_llm_call_id)
            and model_grounding_active(self.config, tick)
        ):
            if existing_id is None:
                self._log_grounding_rejection(
                    agent_id,
                    key,
                    raw_value,
                    tick,
                    source,
                    source_llm_call_id,
                    reason="missing_model_baseline",
                    old_value=None,
                )
                raise ValueError(
                    "grounded model belief update requires an existing baseline")
            if abs(raw_value - old_value) > self.model_max_reserved_step:
                self._log_grounding_rejection(
                    agent_id,
                    key,
                    raw_value,
                    tick,
                    source,
                    source_llm_call_id,
                    reason="model_reserved_step_limit",
                    old_value=old_value,
                )
                raise ValueError(
                    "grounded model belief update exceeds the configured step")
        if existing_id is not None:
            if cache_eligible and self._pending_belief_updates is not None:
                self._pending_belief_updates[existing_id] = (normalized, tick)
            else:
                self.store.update(
                    "beliefs", existing_id, value=normalized, updated_tick=tick)
            if cache_eligible and belief_cache is not None:
                belief_cache[cache_key] = (existing_id, normalized)
        else:
            new_id = self.store.insert("beliefs", agent_id=agent_id, key=key, value=normalized,
                                       updated_tick=tick)
            if cache_eligible and belief_cache is not None:
                belief_cache[cache_key] = (new_id, normalized)

        if self.audit_history:
            payload = {
                "agent_id": agent_id, "key": key, "old_value": old_value,
                "raw_value": raw_value, "new_value": normalized,
                "normalized": normalized != raw_value, "source": source,
                "source_llm_call_id": source_llm_call_id,
            }
            phase = "MEMORY" if source == "memory" else (
                "NIGHT_CLOSE" if source == "genesis" else "EXECUTION")
            if normalized != raw_value:
                self.store.log_event(
                    tick, "belief_update_normalized", payload, phase=phase,
                    subject_type="agent", subject_id=agent_id, importance=1.0)
            self.store.log_event(
                tick, "belief_updated", payload, phase=phase,
                subject_type="agent", subject_id=agent_id, importance=0.5)
        return normalized

    def _is_model_authored(self, source_llm_call_id: Optional[int]) -> bool:
        if source_llm_call_id is None:
            return False
        provider = self.store.scalar(
            "SELECT provider FROM llm_calls WHERE id=?",
            (int(source_llm_call_id),),
            default=None,
        )
        return str(provider or "").lower() != "scripted"

    def _log_grounding_rejection(
        self,
        agent_id: int,
        key: str,
        raw_value: float,
        tick: int,
        source: str,
        source_llm_call_id: Optional[int],
        *,
        reason: str,
        old_value: Optional[float],
    ) -> None:
        self.store.log_event(
            tick,
            "belief_update_rejected",
            {
                "agent_id": agent_id,
                "key": key,
                "old_value": old_value,
                "raw_value": raw_value,
                "reason": reason,
                "source": source,
                "source_llm_call_id": source_llm_call_id,
                "model_max_reserved_step": self.model_max_reserved_step,
            },
            phase="MEMORY" if source == "memory" else "EXECUTION",
            subject_type="agent",
            subject_id=agent_id,
            importance=1.0,
        )

    def apply_belief_updates(
        self,
        agent_id: int,
        updates: list[dict],
        tick: int,
        *,
        source: str = "direct",
        source_llm_call_id: Optional[int] = None,
    ) -> None:
        if not updates:
            return
        if (
            self._belief_cache is not None
            and self._pending_belief_updates is not None
            and source_llm_call_id is None
        ):
            from datetime import datetime, timezone
            now = datetime.now(timezone.utc).isoformat()
            override = getattr(self.store, "_event_phase_override", None)
            phase = "MEMORY" if source == "memory" else (
                "NIGHT_CLOSE" if source == "genesis" else "EXECUTION")
            effective_phase = override if (override is not None and phase == "NIGHT_CLOSE") else phase
            event_rows: list[tuple] = []
            for u in updates:
                if not isinstance(u, dict):
                    continue
                key = u.get("key")
                if key is None:
                    continue
                try:
                    raw_value = float(u.get("value", 0.0))
                except (TypeError, ValueError, OverflowError):
                    continue
                key_str = str(key)
                if not math.isfinite(raw_value):
                    if self.audit_history:
                        event_rows.append((
                            tick,
                            "MEMORY" if source == "memory" else "EXECUTION",
                            "belief_update_rejected",
                            "agent",
                            agent_id,
                            1.0,
                            json.dumps({
                                "agent_id": agent_id, "key": key_str,
                                "raw_value": str(raw_value), "reason": "non_finite",
                                "source": source, "source_llm_call_id": None,
                            }),
                            now,
                        ))
                    continue
                normalized = raw_value
                if self.enforce_reserved_ranges:
                    bounds = self._reserved_range(key_str)
                    if bounds is not None:
                        normalized = min(bounds[1], max(bounds[0], raw_value))
                cache_key = (int(agent_id), key_str)
                cache_eligible = (
                    self._belief_cache_agents is None
                    or int(agent_id) in self._belief_cache_agents
                )
                cached = self._belief_cache.get(cache_key) if cache_eligible else None
                if cached is not None:
                    existing_id, old_value = cached
                    self._pending_belief_updates[existing_id] = (normalized, tick)
                    self._belief_cache[cache_key] = (existing_id, normalized)
                else:
                    existing_row = self.store.query_one(
                        "SELECT id, value FROM beliefs WHERE agent_id=? AND key=?",
                        (agent_id, key_str),
                    )
                    if existing_row is not None:
                        existing_id = int(existing_row["id"])
                        old_value = float(existing_row["value"])
                        if cache_eligible:
                            self._pending_belief_updates[existing_id] = (normalized, tick)
                            self._belief_cache[cache_key] = (existing_id, normalized)
                        else:
                            self.store.update(
                                "beliefs", existing_id, value=normalized, updated_tick=tick
                            )
                    else:
                        old_value = None
                        new_id = self.store.insert(
                            "beliefs", agent_id=agent_id, key=key_str,
                            value=normalized, updated_tick=tick)
                        if cache_eligible:
                            self._belief_cache[cache_key] = (new_id, normalized)
                if self.audit_history:
                    payload_json = json.dumps({
                        "agent_id": agent_id, "key": key_str, "old_value": old_value,
                        "raw_value": raw_value, "new_value": normalized,
                        "normalized": normalized != raw_value, "source": source,
                        "source_llm_call_id": None,
                    })
                    if normalized != raw_value:
                        event_rows.append((
                            tick, effective_phase, "belief_update_normalized",
                            "agent", agent_id, 1.0, payload_json, now,
                        ))
                    event_rows.append((
                        tick, effective_phase, "belief_updated",
                        "agent", agent_id, 0.5, payload_json, now,
                    ))
            if event_rows:
                self.store.log_events_many(event_rows)
            return
        for u in updates:
            if not isinstance(u, dict):
                # Model-authored updates may be malformed; skip, never crash.
                continue
            key = u.get("key")
            if key is None:
                continue
            try:
                self.set_belief(
                    agent_id, str(key), float(u.get("value", 0.0)), tick,
                    source=source, source_llm_call_id=source_llm_call_id)
            except (TypeError, ValueError, OverflowError):
                continue
