"""Newsroom + evening conversations (PRD R5, TECH-SPEC §10).

Reporters draw ONLY on true sim events (the tick's event digest, filtered by a
newsworthiness heuristic); framing/selection is theirs (scripted or LLM per
routing). Stories cite source_event_ids so coverage can be audited against ground
truth (distortion index). Conversations pair socially-connected agents; lines
heard become observations → memory → beliefs. This is the rumor medium.
"""
from __future__ import annotations

import asyncio
from bisect import bisect_left
from collections import deque
from functools import lru_cache
from itertools import accumulate
import json
import math
import re
from typing import Optional

from engine.core import Economy
from engine.keyed_random import daily_draw, daily_seed, person_key, policy_seed
from engine.local_participation import is_local
from engine.semantics import AGENT_HARNESS_SEMANTICS_VERSION
from engine.store import load_json
from llm.gateway import (
    Gateway,
    LLMRequest,
    ReplayReferenceError,
    sanitize_provider_text,
)
from agents.memory import Memory
from agents.numeric_grounding import (
    model_grounding_active,
    narrative_numbers_are_grounded,
    sanitize_model_numeric_narrative,
)
from agents.policies import conversation_turn
from world.event_visibility import (
    PUBLIC_REPORTABLE_EVENT_KINDS,
    public_event_payload,
)


DEFAULT_CONVERSATION_THEMES = [
    "household budgets and the price of essentials",
    "job security, hiring, and workplace changes",
    "wages and the cost of living",
    "saving, borrowing, and confidence in local banks",
    "local businesses, inventory, and changing prices",
    "health costs and financial resilience",
    "how market moves affect ordinary households",
]
_LINE_KEY_RE = re.compile(r"[^a-z0-9]+")
_UNGROUNDED_DETAIL_RES = tuple(
    re.compile(pattern)
    for pattern in (
        r"\b(linkedin|attorneys?|arbitration|non[- ]?compete|lawsuits?|litigat\w*|"
        r"legal team|client list|discovery)\b",
        r"\b(last (?:week|month|year)|years? ago|yesterday|next term|two miles|"
        r"since we last)\b",
        r"\b(?:i|we) (?:know|heard|saw|started|kept|have|had|used to|work at|"
        r"spoke to|sat down)\b",
        r"\bmy (?:contract|employer|school|shop|clients?|suppliers?|books?|receipts?|"
        r"coworkers?|manager|neighbou?r|family|friends?|portfolio|pipeline)\b",
        r"\b(?:people|someone) (?:i know|over at|on the inside)\b",
        r"\b(?:the school|the shop|the office|the factory)\b",
        r"\b(?:had to know|knew those|welcome mat|paperwork)\b",
    )
)
_OFFWORLD_UNGROUNDED_RE = _UNGROUNDED_DETAIL_RES[0]
_FIRST_PERSON_RE = re.compile(
    r"\b(i|i'm|i've|i'd|i'll|me|my|mine|we|we're|we've|we'd|we'll|"
    r"us|our|ours)\b"
)
_CAUTIOUS_MODAL_RE = re.compile(
    r"\?|\b(may|might|could|seems?|appears?|perhaps|possibly|uncertain|"
    r"risk|worry|wonder|likely)\b"
)


def _output_budget(config: dict, key: str, historical_default: int, tick: int) -> int:
    """Resolve a structured-output budget without changing pre-activation replay."""
    llm = config.get("llm", {}) or {}
    activation_tick = llm.get("output_budget_activation_tick")
    if activation_tick is not None and int(tick) < int(activation_tick):
        return historical_default
    return int(llm.get(key, historical_default))


def _public_article_projection(
        store, config: dict, article, *, enforcement_tick: int) -> dict:
    """Project one article from canonical public sources and redaction state."""
    row = dict(article)
    raw_source_ids = row.get("source_event_ids", [])
    candidate_ids = (
        raw_source_ids
        if isinstance(raw_source_ids, list)
        else load_json(raw_source_ids, []) or []
    )
    source_ids: list[int] = []
    events = []
    for event_id in candidate_ids:
        if type(event_id) is not int or event_id <= 0 or event_id in source_ids:
            continue
        event = store.query_one(
            "SELECT id,tick,kind,payload_json,importance FROM events WHERE id=?",
            (event_id,),
        )
        if event is None:
            continue
        source_ids.append(event_id)
        events.append({
            "id": int(event["id"]),
            "tick": int(event["tick"]),
            "kind": event["kind"],
            "payload": public_event_payload(
                event["kind"], load_json(event["payload_json"], {}) or {}),
            "importance": float(event["importance"]),
        })
    original_headline = str(row.get("headline") or "").strip()
    original_body = str(row.get("body") or "").strip()
    grounding_enabled = model_grounding_active(config, int(enforcement_tick))
    sanitized_headline = sanitize_model_numeric_narrative(
        original_headline,
        grounding_enabled=grounding_enabled,
        fallback="",
        sources=events,
    )
    sanitized_body = sanitize_model_numeric_narrative(
        original_body,
        grounding_enabled=grounding_enabled,
        fallback="",
        sources=events,
    )
    row["headline"] = sanitized_headline
    row["body"] = sanitized_body
    projection_redacted = (
        sanitized_headline != original_headline
        or sanitized_body != original_body
    )
    if not sanitized_headline or not sanitized_body:
        readable = (
            str(events[0]["kind"]).replace("_", " ")
            if events else "recorded event"
        )
        outlet_name = str(row.get("outlet_name") or "News")
        if not sanitized_headline:
            row["headline"] = f"{outlet_name} archived brief: {readable}"
        if not sanitized_body:
            row["body"] = (
                f"The public event spine recorded {readable}. "
                "Unsupported numeric narrative was removed."
            )
    row["source_event_ids"] = source_ids
    raw_tags = row.get("slant_tags", [])
    row["slant_tags"] = (
        raw_tags if isinstance(raw_tags, list)
        else load_json(raw_tags, []) or []
    )
    raw_persisted_redaction = row.get("numeric_claims_redacted", 0)
    persisted_redacted = (
        raw_persisted_redaction is True
        or (type(raw_persisted_redaction) is int
            and raw_persisted_redaction == 1)
    )
    persisted_reason = row.get("numeric_claims_redaction_reason")
    if not persisted_redacted or persisted_reason not in {
            "missing_source_citation", "ungrounded_numeric_claim"}:
        persisted_reason = None
    row["numeric_claims_redacted"] = bool(
        persisted_redacted or projection_redacted)
    row["numeric_claims_redaction_reason"] = (
        persisted_reason or "ungrounded_numeric_claim"
        if row["numeric_claims_redacted"] else None
    )
    return row


class Newsroom:
    def __init__(self, economy: Economy, gateway: Gateway, config: dict, shocks):
        self.e = economy
        self.store = economy.store
        self.gw = gateway
        self.config = config
        self.shocks = shocks
        # Missing means historical behavior. Fresh maintained profiles opt in
        # explicitly so stored runs replay with the newsroom contract they had
        # when they were created.
        self.daily_news_required = bool(
            config.get("information", {}).get("daily_news_required", False))
        self.outlets = config.get("outlets", [
            {"id": 1, "name": "The Ledger", "slant": "pro-market-sensational"},
            {"id": 2, "name": "Commons Dispatch", "slant": "cautious-pro-labor"},
        ])

    async def publish(self, tick: int) -> list[dict]:
        desks = None
        events = self._salient_events(tick)
        if not events and self.daily_news_required:
            events = self._daily_events(tick)
        if not events and self.daily_news_required:
            # A quiet day is itself a true, engine-observed fact. Persist it
            # before the desks write so every daily brief has an auditable
            # source event instead of inventing activity that did not occur.
            event_id = self.store.log_event(
                tick, "quiet_day", {
                    "summary": "No reportable economic event occurred before the newsroom phase.",
                }, phase="NEWSROOM", importance=0.25)
            events = [{
                "id": event_id, "kind": "quiet_day",
                "payload": {
                    "summary": "No reportable economic event occurred before the newsroom phase.",
                },
                "importance": 0.25,
            }]
        if not events:
            return []
        directives = self.shocks.active_slant_directives(tick) if self.shocks else {}
        # Drafts and the pending article batch are ephemeral. Replay therefore
        # admits the complete newsroom phase atomically: a later desk failure
        # must retry every source row used to rebuild the same pending batch.
        with self.gw.replay_admission(f"newsroom_publish_{tick}"):
            pending = []
            for outlet in self.outlets:
                if self.store.query_one(
                        "SELECT id FROM news_articles WHERE tick=? AND outlet_id=?",
                        (tick, outlet["id"])):
                    continue
                if desks is not None:
                    missing = [role for role in ('reporter', 'editor') if desks[int(outlet['id'])][role] is None]
                    if missing:
                        payload = {'outlet_id': int(outlet['id']), 'missing_roles': missing,
                                   'result': 'publication_paused' if 'editor' in missing else 'editor_direct'}
                        prior = self.store.query_one(
                            "SELECT payload_json FROM events WHERE tick=? AND kind='newsroom_desk_unavailable' "
                            "AND subject_type='outlet' AND subject_id=? ORDER BY id LIMIT 1", (tick, outlet['id']))
                        if prior is None:
                            self.store.log_event(tick, 'newsroom_desk_unavailable', payload, phase='NEWSROOM',
                                                 subject_type='outlet', subject_id=int(outlet['id']), importance=1.0)
                        elif json.loads(prior['payload_json']) != payload:
                            raise ValueError('newsroom desk availability changed within a recorded phase')
                    if desks[int(outlet['id'])]['editor'] is None:
                        continue
                # Two-stage desk (TECH-SPEC §10): the reporter drafts 2–4
                # candidate stories; the editor selects and frames per slant.
                from agents.selection_services import SelectionService
                selector = SelectionService(self.gw, self.config)
                selected_events = events
                if selector.enabled("newsroom", tick):
                    editor = self._desk_agent("editor", outlet["id"], tick=tick)
                    if editor is None:
                        continue
                    selected_events = await selector.choose_news(
                        editor, tick, outlet, events)
                    if not selected_events:
                        if self.daily_news_required:
                            pending.append((outlet, self._ground_article(
                                outlet, None, events, grounding_tick=tick)))
                        continue
                    drafts = []
                else:
                    drafts = await self._report_stories(tick, outlet, events)
                art = await self._write_story(
                    tick, outlet, selected_events, directives.get(outlet["id"]),
                    drafts=drafts)
                if art:
                    pending.append((outlet, art))
            articles = []
            with self.store.savepoint(f"newsroom_{tick}"):
                for outlet, art in pending:
                    aid = self.store.insert(
                        "news_articles", tick=tick, outlet_id=outlet["id"],
                        outlet_name=outlet["name"], headline=art["headline"][:200],
                        body=art.get("body", "")[:2000],
                        slant_tags=json.dumps(
                            art.get("slant_tags", [outlet["slant"]])),
                        source_event_ids=json.dumps(
                            art.get("source_event_ids", [])),
                        tone=float(art.get("tone", 0.0)), truthful=1,
                        numeric_claims_redacted=int(bool(
                            art.get("numeric_claims_redacted", False))),
                        numeric_claims_redaction_reason=(
                            art.get("numeric_claims_redaction_reason")
                            if art.get("numeric_claims_redacted", False)
                            else None))
                    # Mirror the article into the v2 claim/exposure economy.
                    # This adapter never fabricates a second source of truth.
                    self.e.information.register_news_article(
                        tick, aid, int(outlet["id"]), art["headline"],
                        art.get("body", ""),
                        [int(item) for item in art.get("source_event_ids", [])],
                        float(art.get("tone", 0.0)),
                        author_agent_id=self._desk_agent(
                            "editor", int(outlet["id"])),
                        slant=float(art.get("slant_score", 0.0)))
                    self.store.log_event(tick, "news_published", {
                        "article_id": aid, "outlet_id": outlet["id"],
                        "outlet": outlet["name"], "headline": art["headline"],
                        "tone": art.get("tone", 0.0)},
                        phase="NEWSROOM", importance=1.5)
                    articles.append(art)
            return articles

    def _daily_events(self, tick: int) -> list[dict]:
        """Return true events for a low-salience daily brief.

        The normal desk still leads with material events. This path exists only
        for profiles that promise daily publication and never reaches backward
        to another tick, so a story cannot silently recycle yesterday's news.
        """
        kinds = tuple(sorted(PUBLIC_REPORTABLE_EVENT_KINDS))
        placeholders = ",".join("?" for _ in kinds)
        rows = self.store.query(
            f"SELECT * FROM events WHERE tick=? AND kind IN ({placeholders}) "
            "ORDER BY importance DESC, id LIMIT 12", (tick, *kinds))
        return [{
            "id": int(row["id"]), "tick": int(row["tick"]), "kind": row["kind"],
            "payload": public_event_payload(
                row["kind"], load_json(row["payload_json"], {}) or {}),
            "importance": float(row["importance"]),
        } for row in rows]

    def _logical_source_event_id(self, source_event_id: int,
                                 events: list[dict]) -> Optional[int]:
        """Resolve a recorded replay event ID to this database's local ID.

        Event IDs are SQLite surrogates. Operational participant events can
        shift them between a source run and an otherwise exact replay, so a
        recorded newsroom response must be matched by deterministic event
        contents before its citation is accepted locally. Ambiguous or missing
        matches fail closed.
        """
        replay_conn = getattr(self.gw, "replay_conn", None)
        if replay_conn is None:
            return source_event_id if any(
                int(event["id"]) == source_event_id for event in events) else None

        def replay_reference_error(reason: str):
            raise ReplayReferenceError(
                f"newsroom source event {source_event_id}: {reason}")

        source = replay_conn.execute(
            "SELECT tick,kind,payload_json,importance FROM events WHERE id=?",
            (source_event_id,)).fetchone()
        if source is None:
            # Preserve the live contract: a model-invented citation was already
            # invalid in the source run, so replay must take the same brief
            # fallback instead of treating it as replay divergence.
            return None

        # Use the event digest that was actually persisted with the recorded
        # editor request.  Rebuilding it from the finalized source event table
        # is unsafe because later same-tick events were not visible to the desk.
        source_digests: dict[str, list[dict]] = {}
        source_calls = replay_conn.execute(
            "SELECT request_json FROM llm_calls WHERE tick=? AND purpose='newsroom' "
            "ORDER BY id", (int(source["tick"]),)).fetchall()
        for call in source_calls:
            request = load_json(call["request_json"], {}) or {}
            context = request.get("context", {}) if isinstance(request, dict) else {}
            digest = context.get("salient_events", []) \
                if isinstance(context, dict) else []
            if not isinstance(digest, list) or not all(
                    isinstance(event, dict) for event in digest):
                continue
            if not any(type(event.get("id")) is int
                       and int(event["id"]) == source_event_id
                       for event in digest):
                continue
            key = json.dumps(
                digest, sort_keys=True, separators=(",", ":"),
                ensure_ascii=False)
            source_digests[key] = digest
        if len(source_digests) != 1:
            # Existing but out-of-prompt citations are also invalid model input,
            # not evidence that a valid source occurrence disappeared locally.
            return None

        source_digest = next(iter(source_digests.values()))
        source_payload = public_event_payload(
            source["kind"], load_json(source["payload_json"], {}) or {})
        source_candidates = []
        for event in source_digest:
            event_id = event.get("id")
            try:
                same_tick = (
                    int(event.get("tick", source["tick"])) == int(source["tick"]))
                same_importance = (
                    float(event.get("importance")) == float(source["importance"]))
            except (TypeError, ValueError):
                continue
            if (type(event_id) is int and same_tick and same_importance
                    and str(event.get("kind")) == str(source["kind"])
                    and event.get("payload") == source_payload):
                source_candidates.append(int(event_id))
        if (source_event_id not in source_candidates
                or len(source_candidates) != len(set(source_candidates))):
            return None

        local_candidates = []
        for event in events:
            local = self.store.query_one(
                "SELECT tick,kind,payload_json,importance FROM events WHERE id=?",
                (int(event["id"]),))
            if (local is not None
                    and int(local["tick"]) == int(source["tick"])
                    and str(local["kind"]) == str(source["kind"])
                    and public_event_payload(
                        local["kind"], load_json(local["payload_json"], {}) or {}
                    ) == source_payload
                    and float(local["importance"]) == float(source["importance"])):
                local_candidates.append(int(event["id"]))
        if (len(source_candidates) != len(local_candidates)
                or len(local_candidates) != len(set(local_candidates))):
            replay_reference_error(
                "logical occurrence cardinality mismatch "
                f"(source={len(source_candidates)}, local={len(local_candidates)})")
        occurrence = source_candidates.index(source_event_id)
        if occurrence >= len(local_candidates):
            replay_reference_error(
                f"logical occurrence ordinal {occurrence} is unavailable locally")
        return local_candidates[occurrence]

    def _ground_article(self, outlet: dict, article: Optional[dict],
                        events: list[dict], *,
                        directive: Optional[str] = None,
                        grounding_tick: Optional[int] = None) -> Optional[dict]:
        """Fail closed to a deterministic brief when source provenance is bad."""
        if not events:
            return None
        art = dict(article) if isinstance(article, dict) else {}
        headline = art.get("headline")
        body = art.get("body", "")
        raw_tags = art.get("slant_tags")
        raw_tone = art.get("tone", 0.0)
        contract_valid = (
            isinstance(headline, str) and bool(headline.strip())
            and isinstance(body, str)
            and isinstance(raw_tags, list)
            and all(isinstance(tag, str) for tag in raw_tags)
            and type(raw_tone) in {int, float}
            and math.isfinite(float(raw_tone))
        )
        raw_sources = art.get("source_event_ids", [])
        all_sources_valid = isinstance(raw_sources, list) and bool(raw_sources)
        if not isinstance(raw_sources, list):
            raw_sources = []
        source_ids = []
        for value in raw_sources:
            # Provider citations are a typed protocol.  Coercing strings or
            # booleans would make malformed/dangling references look valid.
            if type(value) is not int:
                all_sources_valid = False
                continue
            local_event_id = self._logical_source_event_id(value, events)
            if local_event_id is None:
                all_sources_valid = False
            elif local_event_id not in source_ids:
                source_ids.append(local_event_id)

        cited_events = [
            event for event in events if int(event["id"]) in source_ids
        ]
        effective_tick = grounding_tick
        if effective_tick is None:
            effective_tick = int(events[0].get("tick", self.store.tick) or 0)
        numeric_claims_valid = (
            not model_grounding_active(self.config, int(effective_tick))
            or (
                narrative_numbers_are_grounded(str(headline or ""), cited_events)
                and narrative_numbers_are_grounded(str(body or ""), cited_events)
            )
        )

        # An editor response without a valid local source is not publishable.
        # A compact engine-written brief preserves the daily promise without
        # manufacturing facts or hiding the provider contract failure.
        citation_invalid = not source_ids or not all_sources_valid
        numeric_redacted = bool(
            contract_valid and (citation_invalid or not numeric_claims_valid))
        if (not contract_valid or not source_ids or not all_sources_valid
                or not numeric_claims_valid):
            event = events[0]
            kind = str(event.get("kind", "event"))
            readable = kind.replace("_", " ")
            art = {
                "headline": f"{outlet['name']} daily brief: {readable}",
                "body": (
                    f"The event spine recorded {readable} today. "
                    "This brief is grounded in today's recorded public event."),
                "tone": 0.0,
                "slant_tags": [outlet.get("slant", "neutral"), "daily-brief"],
                "source_event_ids": [int(event["id"])],
            }
        else:
            art["headline"] = sanitize_provider_text(headline).strip()
            art["body"] = sanitize_provider_text(body).strip()
            art["source_event_ids"] = source_ids
            art["slant_tags"] = [
                sanitize_provider_text(tag).strip()[:80]
                for tag in raw_tags if sanitize_provider_text(tag).strip()
            ] or [outlet.get("slant", "neutral")]
            art["tone"] = max(-1.0, min(1.0, float(raw_tone)))
            if directive:
                art["tone"] = max(-1.0, art["tone"] - 0.3)
                art["slant_tags"].append("directed")
        art["numeric_claims_redacted"] = numeric_redacted
        art["numeric_claims_redaction_reason"] = (
            (
                "missing_source_citation"
                if citation_invalid else "ungrounded_numeric_claim"
            )
            if numeric_redacted else None)
        return art

    def public_article_projection(
        self, article, *, enforcement_tick: int,
    ) -> dict:
        """Return a public article without promoting unsupported stored math."""
        return _public_article_projection(
            self.store, self.config, article,
            enforcement_tick=enforcement_tick)

    def _salient_events(self, tick: int) -> list[dict]:
        kinds = tuple(sorted(PUBLIC_REPORTABLE_EVENT_KINDS - {"quiet_day"}))
        placeholders = ",".join("?" for _ in kinds)
        rows = self.store.query(
            f"SELECT * FROM events WHERE tick=? AND importance>=1.5 "
            f"AND kind IN ({placeholders}) ORDER BY importance DESC, id LIMIT 12",
            (tick, *kinds))
        out = []
        for r in rows:
            out.append({"id": int(r["id"]), "tick": int(r["tick"]), "kind": r["kind"],
                        "payload": public_event_payload(
                            r["kind"], load_json(r["payload_json"], {}) or {}),
                        "importance": float(r["importance"])})
        return out

    def _desk_agent(self, role: str, outlet_id: int, *, tick: int | None = None) -> Optional[int]:
        row = self.store.query_one(
            "SELECT id FROM agents WHERE role=? AND alive=1 "
            "AND json_extract(personality_json,'$.outlet_id')=?", (role, outlet_id))
        return int(row["id"]) if row else None

    async def _report_stories(self, tick: int, outlet: dict, events: list[dict]) -> list[dict]:
        """Reporter stage: draft 2–4 candidate stories from the day's true events."""
        desk_agent = self._desk_agent('reporter', outlet['id'], tick=tick)
        context = {"tick": tick, "outlet": outlet, "salient_events": events,
                   "rng_seed": tick * 37 + outlet["id"]}
        if self.e.engine_semantics_version >= 16:
            context["rng_seed"] = daily_seed(int(self.config.get("seed", 42)), "policy.reporter", tick, outlet["id"])
        if self.e.engine_semantics_version >= 7:
            context["engine_semantics_version"] = self.e.engine_semantics_version
        system = ("You are a reporter in a simulated economy. From the given TRUE events draft "
                  "2-4 short candidate stories as JSON: {\"stories\": [{\"headline\":..., "
                  "\"body\":..., \"tone\": -1..1, \"kind\":..., \"source_event_ids\":[...]}]}. "
                  "Report only what the events support; no invented facts.")
        if model_grounding_active(self.config, tick):
            system += (
                " Do not calculate or estimate numeric values. Copy a number "
                "only when it appears exactly in a supplied event."
            )
        req = LLMRequest(role="reporter", purpose="reporter", system=system,
                         user=json.dumps({"events": events})[:3000], context=context,
                         agent_id=desk_agent,
                         tick=tick, max_tokens=_output_budget(
                             self.config, "reporter_max_tokens", 500, tick))
        resp = await self.gw.complete(req)
        env = resp.parsed if isinstance(resp.parsed, dict) else {}
        stories = env.get("stories", [])
        return stories if isinstance(stories, list) else []

    async def _write_story(self, tick: int, outlet: dict, events: list[dict],
                           directive: Optional[str], drafts: Optional[list[dict]] = None
                           ) -> Optional[dict]:
        """Editor stage: select one draft and frame it per the outlet's slant.
        Falls back to composing directly from events when the reporter came back
        empty (robustness with real LLMs)."""
        desk_agent = self._desk_agent('editor', outlet['id'], tick=tick)
        context = {"tick": tick, "outlet": outlet, "salient_events": events,
                   "drafts": drafts or [], "directive": directive,
                   "rng_seed": tick * 31 + outlet["id"]}
        if self.e.engine_semantics_version >= 16:
            context["rng_seed"] = daily_seed(int(self.config.get("seed", 42)), "policy.editor", tick, outlet["id"])
        if self.e.engine_semantics_version >= 7:
            context["engine_semantics_version"] = self.e.engine_semantics_version
        user = json.dumps({"outlet": outlet, "drafts": drafts or [], "events": events,
                           "directive": directive})[:3000]
        system = ("You are the editor of a simulated-economy news outlet. Pick the ONE candidate "
                  "story that best fits your outlet's slant (or compose from the events if no "
                  "drafts), then frame it. Reply as JSON: {\"headline\":..., \"body\":..., "
                  "\"tone\": -1..1, \"slant_tags\":[...], \"source_event_ids\":[...]}. "
                  "Only use the given true events; framing and selection reflect your slant.")
        if model_grounding_active(self.config, tick):
            system += (
                " Do not calculate or estimate numeric values. Copy a number "
                "only when it appears exactly in a supplied event."
            )
        req = LLMRequest(role="editor", purpose="newsroom", system=system, user=user,
                         context=context, agent_id=desk_agent,
                         tick=tick, max_tokens=_output_budget(
                             self.config, "newsroom_max_tokens", 400, tick))
        resp = await self.gw.complete(
            req,
            parsed_transform=lambda parsed: self._ground_article(
                outlet, parsed if isinstance(parsed, dict) else {}, events,
                directive=directive, grounding_tick=tick),
        )
        art = resp.parsed if isinstance(resp.parsed, dict) else {}
        return art


class Conversations:
    def __init__(self, economy: Economy, gateway: Gateway, config: dict):
        self.e = economy
        self.store = economy.store
        self.gw = gateway
        self.config = config
        self.mem = Memory(self.store)
        self.turns = int(config.get("conversations", {}).get("turns", 3))
        self.coverage_first = bool(
            config.get("conversations", {}).get("coverage_first", False))
        self._recent_limit = int(
            config.get("conversations", {}).get("recent_utterance_limit", 12))
        self._recent_per_source = max(2, self._recent_limit // 3)
        self._recent_global: deque[str] = deque(maxlen=self._recent_per_source)
        self._recent_by_agent: dict[int, deque[str]] = {}
        self._recent_by_topic: dict[str, deque[str]] = {}
        self._used_line_keys: set[str] = set()
        self._similarity_cache: dict[str, tuple[str, frozenset[str], frozenset[tuple[str, str, str]]]] = {}
        self._prior_index_cache: dict[tuple[str, ...], tuple[
            set[str],
            list[frozenset[str]],
            list[int],
            dict[str, list[int]],
            list[int],
            dict[tuple[str, str, str], list[int]],
        ]] = {}
        self._shared_topic_cache_tick: tuple | None = None
        self._shared_topic_cache_pool: list[str] = []
        self._ties_cache_key: tuple[int, int] | None = None
        self._ties_cache_edges: list[tuple[int, int, float]] = []
        self._base_pool_sig: tuple | None = None
        self._base_pool: list[tuple[float, int, int]] = []
        self._base_pool_raw: list[tuple[float, bool]] = []
        self._base_pool_adj: dict[int, list[int]] = {}
        self.reload_history()

    def reload_history(self) -> None:
        """Rebuild in-memory utterance caches from committed SQLite rows."""
        self._recent_global.clear()
        self._recent_by_agent.clear()
        self._recent_by_topic.clear()
        self._used_line_keys.clear()
        self._prior_index_cache.clear()
        for row in self.store.query(
                "SELECT m.agent_id, m.text, c.topic FROM messages m "
                "JOIN conversations c ON c.id=m.conv_id ORDER BY m.id"):
            self._remember_line(int(row["agent_id"]), row["topic"], str(row["text"]))

    def plan_pairs(self, tick: int) -> list[tuple[int, int]]:
        return self._sample_pairs(tick, self.gw.governor.conversation_pairs())

    async def evening(self, tick: int,
                      pairs: Optional[list[tuple[int, int]]] = None) -> int:
        pairs = self.plan_pairs(tick) if pairs is None else pairs
        count = 0
        for topic_slot, (a, b) in enumerate(pairs):
            await self._converse(tick, a, b, topic_slot=topic_slot)
            count += 1
            # A scripted completion need not suspend. Yield only after the
            # conversation's atomic writes and recent-line state are complete.
            await asyncio.sleep(0)
        return count

    def _sample_pairs(self, tick: int, k: int) -> list[tuple[int, int]]:
        if k <= 0:
            return []
        civic_presence = (
            int(self.config.get("engine_semantics_version", 1)) >= 12
            and bool(self.config.get("city", {}).get("enabled", False))
        )
        sem_ver = int(self.config.get("engine_semantics_version", 1))
        external_actors: set[int] = set()
        if sem_ver >= AGENT_HARNESS_SEMANTICS_VERSION:
            external_actors = {
                int(aid) for (aid,) in self.store.query_tuples(
                    "SELECT DISTINCT actor_id FROM external_agent_connections WHERE actor_id IS NOT NULL"
                )
            }
        if civic_presence:
            ties = self.store.query_tuples(
                "SELECT t.agent_a,t.agent_b,t.weight,"
                "x.retired,y.retired "
                "FROM social_ties t "
                "JOIN agents x ON x.id=t.agent_a "
                "JOIN agents y ON y.id=t.agent_b "
                "JOIN effective_presence px "
                "ON px.agent_id=t.agent_a AND px.tick=? AND px.slot='evening' "
                "JOIN effective_presence py "
                "ON py.agent_id=t.agent_b AND py.tick=px.tick "
                "AND py.slot=px.slot AND py.place_id=px.place_id "
                "WHERE x.alive=1 AND y.alive=1",
                (int(tick),),
            )
            if not ties:
                return []
            if sem_ver >= 15:
                minors = {int(aid) for (aid,) in self.store.query_tuples("SELECT id FROM agents WHERE age<18")}
                ties = [tie for tie in ties if int(tie[0]) not in minors and int(tie[1]) not in minors]
            if external_actors:
                ties = [tie for tie in ties if int(tie[0]) not in external_actors and int(tie[1]) not in external_actors]
                if not ties:
                    return []
        weighted = []
        participation: dict[int, int] = {}
        if self.coverage_first:
            for (raw_pids,) in self.store.query_tuples(
                    "SELECT participant_ids FROM conversations ORDER BY id"):
                for agent_id in load_json(raw_pids, []):
                    aid = int(agent_id)
                    participation[aid] = participation.get(aid, 0) + 1
        keyed = self.e.engine_semantics_version >= 16
        retiree_mult = (
            max(1.0, float(self.config.get("conversations", {}).get("retiree_pair_weight", 1.75)))
            if sem_ver >= 7 else 1.0
        )
        salient = {int(aid) for (aid,) in self.store.query_tuples(
            "SELECT DISTINCT agent_id FROM memories WHERE tick>=? AND importance>=2.5", (tick - 1,))}
        if not civic_presence:
            skip_minors = sem_ver >= 15
            tie_meta = self.store.query_tuples(
                "SELECT COALESCE(MAX(id),0), COUNT(*), "
                "COALESCE(SUM(weight),0.0), COALESCE(SUM(weight * id),0.0) "
                "FROM social_ties"
            )[0]
            pop_sig = self.store.query_tuples(
                "SELECT COUNT(*), COALESCE(SUM(id),0), COALESCE(SUM(retired),0), "
                "COALESCE(SUM(CASE WHEN age < 18 THEN 1 ELSE 0 END),0) "
                "FROM agents WHERE alive=1"
            )[0]
            full_sig = (
                (int(tie_meta[0]), int(tie_meta[1]), float(tie_meta[2]), float(tie_meta[3])),
                pop_sig,
                retiree_mult,
                skip_minors,
                tuple(sorted(external_actors)),
            )
            if self._base_pool_sig != full_sig:
                # Match the exact canonical JOIN scan order (agent_a ASC,
                # social_ties.id ASC via ix_agents_alive + ix_ties_a) while
                # avoiding the slow 3-way SQLite nested-loop join.
                alive_retired: dict[int, bool] = {}
                minors: set[int] = set()
                for aid, a_ret, a_age in self.store.query_tuples(
                    "SELECT id, retired, age FROM agents WHERE alive=1"
                ):
                    aid_i = int(aid)
                    alive_retired[aid_i] = bool(a_ret)
                    if skip_minors and a_age is not None and int(a_age) < 18:
                        minors.add(aid_i)
                raw_ties = self.store.query_tuples(
                    "SELECT agent_a, id, agent_b, weight FROM social_ties"
                )
                raw_ties.sort()
                base_pool: list[tuple[float, int, int]] = []
                base_raw: list[tuple[float, bool]] = []
                adj: dict[int, list[int]] = {}
                for a_id, _tid, b_id, w_raw in raw_ties:
                    a_int = int(a_id)
                    b_int = int(b_id)
                    a_ret_b = alive_retired.get(a_int)
                    if a_ret_b is None:
                        continue
                    b_ret_b = alive_retired.get(b_int)
                    if b_ret_b is None:
                        continue
                    if skip_minors and (a_int in minors or b_int in minors):
                        continue
                    if external_actors and (a_int in external_actors or b_int in external_actors):
                        continue
                    w = float(w_raw)
                    has_retiree = retiree_mult != 1.0 and (a_ret_b or b_ret_b)
                    bw = w * retiree_mult if has_retiree else w
                    idx = len(base_pool)
                    base_pool.append((bw, a_int, b_int))
                    base_raw.append((w, has_retiree))
                    lst_a = adj.get(a_int)
                    if lst_a is None:
                        adj[a_int] = [idx]
                    else:
                        lst_a.append(idx)
                    if b_int != a_int:
                        lst_b = adj.get(b_int)
                        if lst_b is None:
                            adj[b_int] = [idx]
                        else:
                            lst_b.append(idx)
                self._base_pool = base_pool
                self._base_pool_raw = base_raw
                self._base_pool_adj = adj
                self._base_pool_sig = full_sig
            if not self._base_pool:
                return []
            if not salient:
                weighted = self._base_pool
            else:
                weighted = self._base_pool.copy()
                base_raw = self._base_pool_raw
                touched: set[int] = set()
                adj = self._base_pool_adj
                for aid in salient:
                    idxs = adj.get(aid)
                    if idxs:
                        touched.update(idxs)
                for idx in touched:
                    _, a_id, b_id = weighted[idx]
                    raw_w, has_retiree = base_raw[idx]
                    # Match original order: salient (*3.0) before retiree_mult.
                    nw = raw_w * 3.0
                    if has_retiree:
                        nw *= retiree_mult
                    weighted[idx] = (nw, a_id, b_id)
            precomputed_total: float | None = None
        else:
            for agent_a, agent_b, weight_raw, a_ret, b_ret in ties:
                a_int = int(agent_a)
                b_int = int(agent_b)
                w = float(weight_raw)
                if a_int in salient or b_int in salient:
                    w *= 3.0
                if retiree_mult != 1.0 and (a_ret or b_ret):
                    w *= retiree_mult
                weighted.append((w, a_int, b_int))
            precomputed_total = None
        # Deterministic weighted sample without replacement via engine PRNG.
        chosen: list[tuple[int, int]] = []
        pool = weighted
        if keyed:
            # A fixed exponential priority per edge, then the existing
            # coverage/disjointness constraints. Weights and eligibility may
            # change endogenously; the underlying uniform draw does not.
            pool = [item for item in pool if math.isfinite(item[0]) and item[0] > 0]
            keys = {aid: person_key(self.store, aid) for aid in sorted({aid for _, a, b in pool for aid in (a, b)})}
            priorities = {}
            for weight, a, b in pool:
                pair_key = tuple(sorted((keys[a], keys[b])))
                u = daily_draw(int(self.config.get("seed", 42)), "conversation.pair", tick, *pair_key)
                priorities[(a, b)] = (-math.log1p(-u) / weight, pair_key)
        used: set[int] = set()
        if not keyed and not self.coverage_first:
            # Fast path preserving exact pool-order PRNG draws and IEEE-754
            # sequential prefix sums via C-level accumulate + bisect_left.
            n_pool = len(pool)
            weights = [item[0] for item in pool]
            removed_idx: set[int] = set()
            remaining = n_pool
            while remaining > 0 and len(chosen) < k:
                total = sum(weights)
                r = self.e.prng.random() * total
                prefix = list(accumulate(weights))
                pick_idx = bisect_left(prefix, r)
                while pick_idx < n_pool and pick_idx in removed_idx:
                    pick_idx += 1
                if pick_idx >= n_pool:
                    for idx in range(n_pool - 1, -1, -1):
                        if idx not in removed_idx:
                            pick_idx = idx
                            break
                removed_idx.add(pick_idx)
                weights[pick_idx] = 0.0
                remaining -= 1
                _, a, b = pool[pick_idx]
                if a in used or b in used:
                    continue
                used.add(a); used.add(b)
                chosen.append((a, b))
            return chosen
        if self.coverage_first:
            if not keyed:
                # Bucket (0, 0) satisfies almost all picks when population >> k;
                # build only the zero-participation bucket first, preserving
                # exact pool order and exact float summation, then fall back to
                # higher buckets only if (0, 0) runs dry.
                pget = participation.get
                if not participation:
                    zero_bucket = pool
                else:
                    zero_bucket = [
                        item for item in pool
                        if not pget(item[1]) and not pget(item[2])
                    ]
                candidates = zero_bucket
                while candidates and len(chosen) < k:
                    if used:
                        candidates = [
                            item for item in candidates
                            if item[1] not in used and item[2] not in used
                        ]
                        if not candidates:
                            break
                    total = sum(w for w, _, _ in candidates)
                    r = self.e.prng.random() * total
                    acc = 0.0
                    pick = candidates[-1]
                    for item in candidates:
                        acc += item[0]
                        if r <= acc:
                            pick = item
                            break
                    _, a, b = pick
                    used.add(a); used.add(b)
                    chosen.append((a, b))
                if len(chosen) >= k:
                    return chosen
            # Group remaining edges by static coverage key (min_cov, max_cov)
            # while preserving exact pool order within every bucket.
            buckets: dict[tuple[int, int], list[tuple[float, int, int]]] = {}
            for item in pool:
                if item[1] in used or item[2] in used:
                    continue
                pa = participation.get(item[1], 0)
                pb = participation.get(item[2], 0)
                cov_key = (pa, pb) if pa <= pb else (pb, pa)
                buckets.setdefault(cov_key, []).append(item)
            ordered_buckets = [buckets[k_cov] for k_cov in sorted(buckets)]
            bucket_idx = 0
            while bucket_idx < len(ordered_buckets) and len(chosen) < k:
                candidates = None
                while bucket_idx < len(ordered_buckets):
                    live = [
                        item for item in ordered_buckets[bucket_idx]
                        if item[1] not in used and item[2] not in used
                    ]
                    if live:
                        ordered_buckets[bucket_idx] = live
                        candidates = live
                        break
                    bucket_idx += 1
                if not candidates:
                    break
                if keyed:
                    pick = min(candidates, key=lambda item: priorities[(item[1], item[2])])
                else:
                    total = sum(w for w, _, _ in candidates)
                    r = self.e.prng.random() * total
                    acc = 0.0
                    pick = candidates[-1]
                    for item in candidates:
                        acc += item[0]
                        if r <= acc:
                            pick = item
                            break
                _, a, b = pick
                used.add(a); used.add(b)
                chosen.append(tuple(sorted((a, b), key=lambda aid: keys[aid])) if keyed else (a, b))
            return chosen
        while pool and len(chosen) < k:
            candidates = pool
            if keyed:
                pick = min(candidates, key=lambda item: priorities[(item[1], item[2])])
            else:
                total = sum(w for w, _, _ in candidates)
                r = self.e.prng.random() * total
                acc = 0.0
                pick = candidates[-1]
                for item in candidates:
                    acc += item[0]
                    if r <= acc:
                        pick = item
                        break
            pool.remove(pick)
            _, a, b = pick
            if a in used or b in used:
                continue
            used.add(a); used.add(b)
            chosen.append(tuple(sorted((a, b), key=lambda aid: keys[aid])) if keyed else (a, b))
            if self.coverage_first:
                participation[a] = participation.get(a, 0) + 1
                participation[b] = participation.get(b, 0) + 1
        return chosen

    async def _converse(self, tick: int, a_id: int, b_id: int,
                        *, topic_slot: int = 0) -> None:
        participant_ids = json.dumps([a_id, b_id])
        if self.store.query_one(
                "SELECT id FROM conversations WHERE tick=? AND participant_ids=?",
                (tick, participant_ids)):
            return
        names = {aid: self.store.scalar("SELECT name FROM agents WHERE id=?", (aid,), default="?")
                 for aid in (a_id, b_id)}
        profiles = {
            aid: dict(self.store.query_one(
                "SELECT name, occupation, age, health, kind, population_tier "
                "FROM agents WHERE id=?", (aid,)))
            for aid in (a_id, b_id)
        }
        rumors = {aid: self._rumor_held(aid, tick) for aid in (a_id, b_id)}
        shared_topic = self._shared_topic(tick, a_id, b_id, topic_slot=topic_slot)
        sem_ver = int(self.config.get("engine_semantics_version", 1))
        grounded_persona = sem_ver >= AGENT_HARNESS_SEMANTICS_VERSION
        speaker_states = (
            {aid: self._grounded_speaker_state(aid, tick) for aid in (a_id, b_id)}
            if grounded_persona else {}
        )
        transcript = []
        for turn in range(self.turns):
            speaker, listener = (a_id, b_id) if turn % 2 == 0 else (b_id, a_id)
            recent_utterances = self._recent_utterances(speaker, shared_topic)
            conversation_so_far = [line["text"] for line in transcript]
            context = {"tick": tick, "speaker_id": speaker,
                       "partner_name": names[listener],
                       "speaker_profile": profiles[speaker],
                       "speaker_rumor_bank": rumors[speaker],
                       "shared_topic": shared_topic,
                       "turn_index": turn,
                       "conversation_so_far": conversation_so_far,
                       "recent_utterances": recent_utterances,
                       "avoid_texts": recent_utterances + conversation_so_far,
                       "rng_seed": tick * 1009 + speaker * 13 + turn}
            if grounded_persona:
                context["speaker_state"] = speaker_states[speaker]["state"]
                context["speaker_memories"] = speaker_states[speaker]["memories"]
                if speaker_states[speaker]["inbox_subjects"]:
                    context["speaker_inbox_subjects"] = speaker_states[speaker]["inbox_subjects"]
            context["rng_seed"] = policy_seed(self.e, "policy.conversation", tick, speaker,
                context["rng_seed"], person_key(self.store, listener), turn)
            if (sem_ver >= 5
                    and profiles[speaker].get("population_tier") != "core"):
                # Peripheral dialogue is generated directly by the bounded,
                # deterministic policy. Only the 100-agent core may create a
                # model-call record in living-world runs.
                env = conversation_turn(context)
                model_authored = False
            else:
                schema = '{"text":"brief natural sentence","rumor_bank":null}'
                if grounded_persona:
                    system_prompt = (
                        "Continue a natural in-world conversation with one brief sentence from "
                        "the speaker to the named partner. Ground your reply in the supplied "
                        "JSON context (speaker_profile, speaker_state, speaker_memories, "
                        "speaker_inbox_subjects, speaker_rumor_bank, and shared_topic). "
                        "First-person reactions grounded in your supplied job, bank, balance, "
                        "memories, or inbox subjects are welcome. Do not invent off-world "
                        "platforms, lawsuits, attorneys, or unmentioned numbers, firms, or events. "
                        "Do not repeat or closely paraphrase conversation_so_far, "
                        "recent_utterances, or avoid_texts. If the previous line asked a "
                        "question, respond directly instead of repeating a question. "
                        "Respond ONLY with JSON matching " + schema
                        + ". Set rumor_bank to an integer from speaker_rumor_bank only when "
                        "the speaker shares that rumor; otherwise use null."
                    )
                else:
                    system_prompt = (
                        "Continue a natural in-world conversation with one brief sentence from "
                        "the speaker to the named partner. Use the shared topic when present, "
                        "and treat the supplied JSON context as the entire factual world. Do not "
                        "invent laws, websites, contracts, lawsuits, investigations, client lists, "
                        "relationships, institutions, or off-screen events. Facts not present in "
                        "the context are unknown; express uncertainty instead of filling gaps. "
                        "Use a cautious modal statement (may, might, could, seems) or a question. "
                        "Do not use first-person pronouns or narrate anecdotes, employer details, "
                        "possessions, private contacts, or past experiences. A general concern based "
                        "on the supplied occupation is allowed, but an unsupported backstory is not. "
                        "Do not repeat or closely paraphrase conversation_so_far, "
                        "recent_utterances, or avoid_texts. If the previous line asked a "
                        "question, respond to it instead of asking the same question again. "
                        "A question is optional; prefer a concrete reaction or personal impact. "
                        "Respond ONLY with JSON matching " + schema
                        + ". Set rumor_bank to an integer from speaker_rumor_bank only when "
                        "the speaker shares that rumor; otherwise use null."
                    )
                req = LLMRequest(
                    role="citizen", purpose="conversation",
                    system=system_prompt,
                    user=json.dumps({
                        key: value for key, value in context.items()
                        if key != "avoid_texts"
                    })[:2400], context=context,
                    agent_id=speaker, tick=tick, max_tokens=_output_budget(
                        self.config, "conversation_max_tokens", 120, tick))
                resp = await self.gw.complete(req, schema_hint=schema)
                env = resp.parsed if isinstance(resp.parsed, dict) else {}
                model_authored = True
            text = str(env.get("text", "")).strip()[:300]
            if model_authored:
                numeric_sources = {
                    "speaker_profile": context["speaker_profile"],
                    "speaker_rumor_bank": context["speaker_rumor_bank"],
                    "shared_topic": context["shared_topic"],
                }
                if grounded_persona:
                    numeric_sources["speaker_state"] = context["speaker_state"]
                    numeric_sources["speaker_memories"] = context["speaker_memories"]
                    if "speaker_inbox_subjects" in context:
                        numeric_sources["speaker_inbox_subjects"] = context["speaker_inbox_subjects"]
                sanitized_text = sanitize_model_numeric_narrative(
                    text,
                    grounding_enabled=model_grounding_active(self.config, tick),
                    fallback="",
                    sources=numeric_sources,
                )
                if sanitized_text:
                    text = str(sanitized_text).strip()[:300]
                    env["text"] = text
                elif text:
                    env = conversation_turn(context)
                    text = str(env.get("text", "")).strip()[:300]
            avoid_texts = recent_utterances + conversation_so_far
            if not text:
                text = self._unique_fallback_line(
                    tick=tick,
                    speaker=speaker,
                    partner_name=str(names[listener]),
                    avoid_texts=avoid_texts,
                )
                env = {"text": text, "rumor_bank": None}
            repeats_question = (
                "?" in text and bool(conversation_so_far)
                and "?" in conversation_so_far[-1]
            )
            prior_index = (
                self._prior_similarity_index(avoid_texts)
                if len(avoid_texts) > 24 else None
            )
            if (repeats_question
                    or self._has_ungrounded_detail(text, grounded_persona=grounded_persona)
                    or self._previously_said(text, avoid_texts, _prior_index=prior_index)):
                fallback_context = dict(context)
                fallback_context["avoid_texts"] = list(avoid_texts)
                rejected_candidates: list[str] = []
                for attempt in range(1, 10):
                    fallback_context["rng_seed"] = (
                        int(context["rng_seed"]) + 104729 * attempt)
                    if self.e.engine_semantics_version >= 16:
                        fallback_context["rng_seed"] = policy_seed(self.e, "policy.conversation_retry",
                            tick, speaker, 0, person_key(self.store, listener), turn, attempt)
                    fallback = conversation_turn(fallback_context)
                    candidate = str(fallback.get("text", "")).strip()[:300]
                    if not self._previously_said(candidate, avoid_texts, _prior_index=prior_index):
                        text = candidate
                        env = fallback
                        break
                    rejected_candidates.append(candidate)
                    fallback_context["avoid_texts"].append(candidate)
                else:
                    text = self._unique_fallback_line(
                        tick=tick,
                        speaker=speaker,
                        partner_name=str(names[listener]),
                        avoid_texts=avoid_texts + rejected_candidates,
                    )
                    env = {"text": text, "rumor_bank": None}
            # The listener hears the line → observation (rumor propagation medium).
            ents = ["conversation", f"agent:{speaker}"]
            rumor_bank = env.get("rumor_bank")
            importance = 1.0
            if rumor_bank is not None:
                ents.append(f"rumor_bank:{int(rumor_bank)}")
                ents.append(f"bank:{int(rumor_bank)}")
                importance = 3.0
                rumors[listener] = int(rumor_bank)  # they may pass it on next turn
            transcript.append({
                "speaker": speaker, "listener": listener, "text": text,
                "importance": importance, "entities": ents,
            })
        with self.store.savepoint(f"conversation_{tick}_{a_id}_{b_id}"):
            conv_id = self.store.insert(
                "conversations", tick=tick, participant_ids=participant_ids,
                topic=shared_topic)
            for seq, line in enumerate(transcript):
                self.store.insert(
                    "messages", conv_id=conv_id, tick=tick,
                    agent_id=line["speaker"], text=line["text"], seq=seq)
                self.mem.observe(
                    line["listener"], tick,
                    f"{names[line['speaker']]} said: {line['text']}",
                    importance=line["importance"], entities=line["entities"])
            self.store.log_event(tick, "conversation", {
                "conv_id": conv_id, "participants": [a_id, b_id],
                "turns": len(transcript)},
                phase="EVENING", importance=0.5)
        for line in transcript:
            self._remember_line(int(line["speaker"]), shared_topic, line["text"])

    def _rumor_held(self, agent_id: int, tick: int) -> Optional[int]:
        rows = self.store.query(
            "SELECT entities_json FROM memories WHERE agent_id=? AND tick>=? AND kind='observation'",
            (agent_id, tick - 3))
        for r in rows:
            for e in load_json(r["entities_json"], []) or []:
                if isinstance(e, str) and e.startswith("rumor_bank:"):
                    return int(e.split(":")[1])
        return None

    def _recent_utterances(self, agent_id: int, topic: Optional[str]) -> list[str]:
        """Return compact no-repeat context from the speaker and this topic."""
        texts = list(reversed(self._recent_global))
        texts.extend(reversed(self._recent_by_agent.get(agent_id, ())))
        if topic:
            texts.extend(reversed(self._recent_by_topic.get(topic.lower(), ())))
        unique: list[str] = []
        seen: set[str] = set()
        limit = self._recent_limit
        sim_features = self._similarity_features
        for text in texts:
            key = sim_features(text)[0]
            if key and key not in seen:
                seen.add(key)
                unique.append(text)
                if len(unique) >= limit:
                    break
        return unique

    def _remember_line(self, agent_id: int, topic: Optional[str], text: str) -> None:
        self._used_line_keys.add(self._line_key(text))
        self._recent_global.append(text)
        agent_lines = self._recent_by_agent.setdefault(
            agent_id, deque(maxlen=self._recent_per_source))
        agent_lines.append(text)
        if topic:
            topic_lines = self._recent_by_topic.setdefault(
                str(topic).lower(), deque(maxlen=self._recent_per_source))
            topic_lines.append(text)

    @staticmethod
    def _line_key(text: str) -> str:
        return _LINE_KEY_RE.sub(" ", text.lower()).strip()

    @staticmethod
    @lru_cache(maxsize=2048)
    def _line_parts(
        text: str,
    ) -> tuple[str, frozenset[str], frozenset[tuple[str, str, str]]]:
        # Cache immutable text features, never a world or its mutable history.
        # Conversation lines are capped at 300 characters at admission.
        key = Conversations._line_key(text)
        if not key:
            return ("", frozenset(), frozenset())
        tokens = key.split()
        shingles = (
            frozenset(zip(tokens, tokens[1:], tokens[2:]))
            if len(tokens) >= 3
            else frozenset()
        )
        return (key, frozenset(tokens), shingles)

    def _similarity_features(
        self, text: str
    ) -> tuple[str, frozenset[str], frozenset[tuple[str, str, str]]]:
        return self._line_parts(text)

    def _prior_similarity_index(self, prior_lines: list[str]):
        cache = self.__dict__.setdefault("_prior_index_cache", {})
        cache_key = tuple(prior_lines)
        cached = cache.get(cache_key)
        if cached is not None:
            return cached
        prior_keys: set[str] = set()
        prior_sets: list[frozenset[str]] = []
        prior_token_lens: list[int] = []
        token_postings: dict[str, list[int]] = {}
        prior_shingle_lens: list[int] = []
        shingle_postings: dict[tuple[str, str, str], list[int]] = {}
        for idx, prior in enumerate(prior_lines):
            pkey, pset, pshingles = self._similarity_features(prior)
            prior_keys.add(pkey)
            prior_sets.append(pset)
            prior_token_lens.append(len(pset))
            for tok in pset:
                plist = token_postings.get(tok)
                if plist is None:
                    token_postings[tok] = [idx]
                else:
                    plist.append(idx)
            prior_shingle_lens.append(len(pshingles))
            for sh in pshingles:
                slist = shingle_postings.get(sh)
                if slist is None:
                    shingle_postings[sh] = [idx]
                else:
                    slist.append(idx)
        built = (
            prior_keys,
            prior_sets,
            prior_token_lens,
            token_postings,
            prior_shingle_lens,
            shingle_postings,
        )
        if len(cache) >= 16:
            cache.clear()
        cache[cache_key] = built
        return built

    def _too_similar(self, text: str, prior_lines: list[str], *, _prior_index=None) -> bool:
        if not prior_lines:
            return False
        key, token_set, shingles = self._similarity_features(text)
        if not key:
            return False
        conversation_config = self.config.get("conversations", {})
        token_threshold = float(conversation_config.get(
            "similarity_jaccard_threshold", 0.82))
        shingle_threshold = float(conversation_config.get(
            "similarity_shingle_threshold", 0.80))
        if _prior_index is None and len(prior_lines) <= 24:
            # Small-window fast path: avoid building an inverted index for <=24 lines.
            n_tokens = len(token_set)
            n_shingles = len(shingles)
            sim_features = self._similarity_features
            for prior in prior_lines:
                pkey, pset, pshingles = sim_features(prior)
                if key == pkey:
                    return True
                if n_tokens and pset:
                    inter = len(token_set & pset)
                    union = n_tokens + len(pset) - inter
                    if union and inter / union >= token_threshold:
                        return True
                if n_shingles and pshingles:
                    overlap = len(shingles & pshingles)
                    smaller = n_shingles if n_shingles < len(pshingles) else len(pshingles)
                    if smaller and overlap / smaller >= shingle_threshold:
                        return True
            return False
        (
            prior_keys,
            prior_sets,
            prior_token_lens,
            token_postings,
            prior_shingle_lens,
            shingle_postings,
        ) = (
            _prior_index
            if _prior_index is not None
            else self._prior_similarity_index(prior_lines)
        )
        if key in prior_keys:
            return True
        n_tokens = len(token_set)
        if n_tokens:
            if token_threshold <= 0.0:
                if any(prior_token_lens):
                    return True
            else:
                min_overlap = max(1, int(token_threshold * n_tokens))
                prefix_len = max(1, n_tokens - min_overlap + 1)
                if prefix_len >= n_tokens:
                    probe_tokens = token_set
                else:
                    probe_tokens = sorted(
                        token_set,
                        key=lambda t: len(token_postings.get(t, ())),
                    )[:prefix_len]
                cand_idxs: set[int] = set()
                for tok in probe_tokens:
                    plist = token_postings.get(tok)
                    if plist:
                        cand_idxs.update(plist)
                for idx in cand_idxs:
                    inter = len(token_set & prior_sets[idx])
                    union = n_tokens + prior_token_lens[idx] - inter
                    if union and inter / union >= token_threshold:
                        return True
        n_shingles = len(shingles)
        if n_shingles:
            if shingle_threshold <= 0.0:
                if any(prior_shingle_lens):
                    return True
            else:
                counts: dict[int, int] = {}
                cget = counts.get
                sget = shingle_postings.get
                for sh in shingles:
                    slist = sget(sh)
                    if slist:
                        for idx in slist:
                            counts[idx] = cget(idx, 0) + 1
                for idx, overlap in counts.items():
                    plen = prior_shingle_lens[idx]
                    smaller = n_shingles if n_shingles < plen else plen
                    if smaller and overlap / smaller >= shingle_threshold:
                        return True
        return False

    def _unique_fallback_line(
            self, *, tick: int, speaker: int, partner_name: str,
            avoid_texts: list[str]) -> str:
        """Return a grounded line outside the bounded scripted phrase bank."""
        openings = (
            "one signal worth watching is",
            "the clearest unresolved question is",
            "a cautious reading should focus on",
            "the next useful comparison is",
            "the practical concern may be",
            "the strongest uncertainty remains",
            "a measured response would track",
            "the part that still needs evidence is",
            "the immediate test could be",
            "the broader issue may be",
        )
        effects = (
            "how household budgets respond",
            "whether hiring plans change",
            "whether prices move before wages",
            "how confidence affects spending",
            "whether smaller firms adjust output",
            "how credit conditions react",
            "whether job security weakens",
            "how demand changes across firms",
            "whether the headline persists",
            "how market concentration develops",
        )
        endings = (
            "before drawing a firm conclusion.",
            "as the next figures arrive.",
            "without assuming the headline tells the whole story.",
            "while the evidence is still limited.",
            "before anyone treats the shift as permanent.",
            "because the current picture remains incomplete.",
        )
        total = len(openings) * len(effects) * len(endings)
        start = (tick * 1009 + speaker * 13) % total
        prior_index = (
            self._prior_similarity_index(avoid_texts)
            if len(avoid_texts) > 24 else None
        )
        for offset in range(total):
            index = (start + offset) % total
            opening_index, remainder = divmod(
                index, len(effects) * len(endings))
            effect_index, ending_index = divmod(remainder, len(endings))
            candidate = (
                f"{partner_name}, {openings[opening_index]} "
                f"{effects[effect_index]} {endings[ending_index]}"
            )[:300]
            if not self._has_ungrounded_detail(candidate):
                already_said = (
                    self._previously_said(candidate, avoid_texts, _prior_index=prior_index)
                    if prior_index is not None
                    else self._previously_said(candidate, avoid_texts)
                )
                if not already_said:
                    return candidate
        return (
            f"{partner_name}, day {tick} still leaves jobs, prices, credit, "
            f"and confidence open to different readings."
        )[:300]

    def _grounded_speaker_state(self, agent_id: int, tick: int) -> dict:
        """Read-only factual snapshot for grounded Semantics-27 evening chats."""
        emp = self.store.query_one(
            "SELECT f.name AS employer_name, e.wage_cents FROM employments e "
            "JOIN firms f ON f.id=e.firm_id WHERE e.agent_id=? AND e.status='active' "
            "ORDER BY e.id DESC LIMIT 1",
            (int(agent_id),),
        )
        acct = self.store.query_one(
            "SELECT a.balance_cents, a.currency_code, b.name AS bank_name "
            "FROM agents ag "
            "LEFT JOIN accounts a ON a.id=ag.checking_account_id "
            "LEFT JOIN banks b ON b.id=a.bank_id "
            "WHERE ag.id=?",
            (int(agent_id),),
        )
        if acct is None or acct["balance_cents"] is None:
            acct = self.store.query_one(
                "SELECT a.balance_cents, a.currency_code, b.name AS bank_name "
                "FROM accounts a LEFT JOIN banks b ON b.id=a.bank_id "
                "WHERE a.owner_type='agent' AND a.owner_id=? AND a.kind='checking' "
                "ORDER BY a.id DESC LIMIT 1",
                (int(agent_id),),
            )
        mems = [
            str(text)[:180] for (text,) in self.store.query_tuples(
                "SELECT text FROM memories WHERE agent_id=? AND demoted=0 AND tick<=? "
                "ORDER BY importance DESC, tick DESC, id DESC LIMIT 3",
                (int(agent_id), int(tick)),
            )
            if str(text or "").strip()
        ]
        inbox_subjects = [
            {"sender_name": str(sender_name), "subject": str(subject)[:120]}
            for sender_name, subject in self.store.query_tuples(
                "SELECT s.name, t.subject FROM comm_deliveries d "
                "JOIN comm_messages m ON m.id=d.message_id "
                "JOIN comm_threads t ON t.id=m.thread_id "
                "JOIN agents s ON s.id=m.sender_agent_id "
                "WHERE d.recipient_agent_id=? AND d.delivery_status='delivered' "
                "AND d.delivery_tick<=? ORDER BY d.delivery_tick DESC, d.id DESC LIMIT 2",
                (int(agent_id), int(tick)),
            )
        ]
        state = {
            "employed": emp is not None,
            "employer_name": str(emp["employer_name"]) if emp else None,
            "wage_cents": int(emp["wage_cents"]) if emp else 0,
            "bank_name": str(acct["bank_name"]) if acct and acct["bank_name"] else None,
            "checking_balance_cents": int(acct["balance_cents"]) if acct else 0,
            "currency_code": str(acct["currency_code"] or "USD") if acct else "USD",
        }
        return {"state": state, "memories": mems, "inbox_subjects": inbox_subjects}

    @staticmethod
    def _has_ungrounded_detail(text: str, *, grounded_persona: bool = False) -> bool:
        """Allow only cautious, impersonal provider lines under legacy semantics,
        or grounded in-world first-person lines under Semantics 27+."""
        lowered = text.lower()
        if grounded_persona:
            return bool(_OFFWORLD_UNGROUNDED_RE.search(lowered))
        if any(pattern.search(lowered) for pattern in _UNGROUNDED_DETAIL_RES):
            return True
        if _FIRST_PERSON_RE.search(lowered):
            return True
        return not bool(_CAUTIOUS_MODAL_RE.search(lowered))

    def _previously_said(self, text: str, prior_lines: list[str], *, _prior_index=None) -> bool:
        if self._line_key(text) in self._used_line_keys:
            return True
        if _prior_index is not None:
            return self._too_similar(text, prior_lines, _prior_index=_prior_index)
        return self._too_similar(text, prior_lines)

    def _shared_topic(self, tick: int, a_id: int | None = None,
                      b_id: int | None = None, *, topic_slot: int = 0) -> Optional[str]:
        """Rotate recent headlines across pairs instead of saturating a day with one topic."""
        cfg = self.config.get("conversations", {})
        lookback = max(1, int(cfg.get("topic_lookback_ticks", 3)))
        art_meta = self.store.query_tuples(
            "SELECT COALESCE(MAX(id),0), COUNT(*) FROM news_articles"
        )[0]
        topic_sig = (
            int(tick),
            int(art_meta[0]),
            int(art_meta[1]),
            int(getattr(self.store, "_rollback_generation", 0)),
        )
        if self._shared_topic_cache_tick == topic_sig:
            topics = list(self._shared_topic_cache_pool)
        else:
            limit = max(2, int(cfg.get("topic_pool_size", 12)))
            rows = self.store.query(
                "SELECT * FROM news_articles WHERE tick>=? "
                "ORDER BY tick DESC, id DESC LIMIT ?",
                (tick - lookback + 1, limit))
            topics = []
            seen: set[str] = set()
            seen_sources: set[tuple[int, ...]] = set()
            for row in rows:
                public_article = _public_article_projection(
                    self.store, self.config, row, enforcement_tick=tick)
                topic = str(public_article["headline"] or "").strip()
                key = topic.lower()
                source_key = tuple(sorted(public_article["source_event_ids"]))
                if source_key and source_key in seen_sources:
                    continue
                if topic and key not in seen:
                    seen.add(key)
                    if source_key:
                        seen_sources.add(source_key)
                    topics.append(topic)
            themes = cfg.get("themes", DEFAULT_CONVERSATION_THEMES)
            theme_topics: list[str] = []
            for theme_value in themes:
                theme = str(theme_value or "").strip()
                key = theme.lower()
                if theme and key not in seen:
                    seen.add(key)
                    theme_topics.append(theme)
            if theme_topics:
                daily_advance = max(1, int(
                    self.config.get("budget", {}).get("conversation_pairs", 1)))
                theme_offset = (max(0, tick - 1) * daily_advance) % len(theme_topics)
                topics.extend(theme_topics[theme_offset:] + theme_topics[:theme_offset])
            self._shared_topic_cache_tick = topic_sig
            self._shared_topic_cache_pool = list(topics)
        if not topics:
            return None

        if a_id is not None and b_id is not None:
            pair_json = (json.dumps([a_id, b_id]), json.dumps([b_id, a_id]))
            prior_rows = self.store.query(
                "SELECT topic FROM conversations WHERE participant_ids IN (?, ?) "
                "AND tick>=? AND topic IS NOT NULL ORDER BY tick DESC",
                (pair_json[0], pair_json[1], tick - lookback))
            prior = {str(row["topic"]).lower() for row in prior_rows}
            fresh = [topic for topic in topics if topic.lower() not in prior]
            if fresh:
                topics = fresh

        return topics[topic_slot % len(topics)]
