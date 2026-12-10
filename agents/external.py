"""External Agent Gateway control, authentication, turn, and replay service."""
from __future__ import annotations

import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import base64
import hashlib
import json
from pathlib import Path
import secrets
import sqlite3
import threading
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit
from uuid import uuid4

from engine.core import Economy
from engine.event_visibility import (
    PUBLIC_REPORTABLE_EVENT_KINDS,
    public_event_payload,
)
from engine.local_participation import residence_changed_after, is_local
from engine.semantics import AGENT_HARNESS_SEMANTICS_VERSION
from engine.store import load_json, open_read_only_connection
from .external_contract import MAX_OAUTH_CLIENTS, ExternalAgentError, hash_external_credential
from .participant import ParticipantError, ParticipantService


SCOPE_WORLD_READ = "world.read"
SCOPE_WORLD_ACT = "world.act"
SCOPE_COMMONS_READ = "commons.read"
SCOPE_COMMONS_WRITE = "commons.write"
SCOPE_MODERATION = "moderation.act"

TIER_SCOPES = {
    "observer": {SCOPE_WORLD_READ, SCOPE_COMMONS_READ},
    "commons": {SCOPE_COMMONS_READ, SCOPE_COMMONS_WRITE},
    "actor": {SCOPE_WORLD_READ, SCOPE_WORLD_ACT, SCOPE_COMMONS_READ, SCOPE_COMMONS_WRITE},
}

_PUBLIC_EVENT_KINDS = tuple(sorted(PUBLIC_REPORTABLE_EVENT_KINDS))
_PUBLIC_EVENT_KIND_PARAMS = ",".join("?" for _ in _PUBLIC_EVENT_KINDS)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None = None) -> str:
    return (value or _now()).isoformat()


def _parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _hash(value: str) -> str:
    return hash_external_credential(value)


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _canonical_hash(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _token(prefix: str) -> str:
    return f"{prefix}{secrets.token_urlsafe(32)}"


def _clean_scopes(scopes: Iterable[str]) -> list[str]:
    return sorted({str(scope).strip() for scope in scopes if str(scope).strip()})


def _redact(value: Any) -> Any:
    """Keep audit details useful without retaining credentials or private prompts."""
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if any(word in lowered for word in (
                    "token", "secret", "credential", "password", "provider_key",
                    "prompt", "chain_of_thought", "private_reasoning")):
                result[str(key)] = "[REDACTED]"
            else:
                result[str(key)] = _redact(item)
        return result
    if isinstance(value, list):
        return [_redact(item) for item in value[:100]]
    if isinstance(value, str):
        return value[:500]
    return value


class ExternalAgentService:
    """One run's authoritative external-agent boundary.

    This service never accepts model configuration or executable payloads. World
    actions are normalized by ``ParticipantService`` and later executed by the
    runtime's existing ``ActionExecutor``.
    """

    def _local_actor(self, actor_id: int) -> bool:
        if self.economy.engine_semantics_version != 21:
            return True
        actor = self.store.query_one("SELECT id,alive,kind,age FROM agents WHERE id=?", (actor_id,))
        return bool(actor and actor["alive"] and actor["kind"] == "citizen" and actor["age"] >= 18
                    and is_local(self.economy, actor_id))

    def _turn_actor(self, actor_id: int) -> bool:
        if self.economy.engine_semantics_version != 21:
            return True
        actor = self.store.query_one('SELECT id,alive,kind,age FROM agents WHERE id=?', (actor_id,))
        return self.participant._controllable(actor)

    def _close_obsolete_residence_turns(self, connection_id: str, actor_id: int) -> None:
        if self.economy.engine_semantics_version != 21:
            return
        for turn in self.store.query(
                "SELECT target_tick,event_cursor FROM external_agent_turns "
                "WHERE connection_id=? AND status IN ('open','submitted') ORDER BY target_tick",
                (connection_id,)):
            if residence_changed_after(self.economy, actor_id, int(turn["event_cursor"])):
                self._close_pending(connection_id, "residence_changed", target_tick=int(turn["target_tick"]))

    def __init__(
        self,
        economy: Economy,
        participant: ParticipantService,
        config: dict,
        *,
        commons_factory: Callable[[Economy], Any] | None = None,
    ):
        self.economy = economy
        self.store = economy.store
        self.participant = participant
        self.config = config
        self._commons_factory = commons_factory
        gateway = config.get("external_gateway", {})
        self.enabled = bool(gateway.get("enabled", True))
        self.audience = str(gateway.get("audience", "agent-economy"))[:200]
        self.personal_token_days = max(1, min(int(gateway.get("personal_token_days", 30)), 365))
        self.access_token_minutes = max(1, min(int(gateway.get("access_token_minutes", 15)), 60))
        self.refresh_token_days = max(1, min(int(gateway.get("refresh_token_days", 30)), 90))
        self.lease_seconds = max(10, min(int(gateway.get("lease_seconds", 60)), 300))
        self.decision_seconds = max(10, min(int(gateway.get("decision_seconds", 120)), 600))
        self.requests_per_minute = max(10, min(int(gateway.get("requests_per_minute", 240)), 10_000))
        self._turn_waiters_lock = threading.Lock()
        self._turn_waiters: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()

    def _notify_turn_waiters(self) -> None:
        """Wake any coroutine waiting in ``collect_online_turns`` immediately."""
        with self._turn_waiters_lock:
            waiters = tuple(self._turn_waiters)
        for loop, event in waiters:
            if not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(event.set)
                except RuntimeError:
                    pass

    # -- human control plane -------------------------------------------------
    def create_connection(
        self, *, tenant_id: str, owner_id: str, display_name: str,
        tier: str, scopes: Iterable[str] | None = None, biography: str = "",
        preferred_occupation: str = "", wake_interval_ticks: int = 1,
        passport_id: str | None = None, issue_personal_credential: bool = True,
    ) -> dict[str, Any]:
        self._require_enabled()
        tier = str(tier)
        if tier not in TIER_SCOPES:
            raise ExternalAgentError(400, "invalid permission tier", "invalid_tier")
        allowed = set(TIER_SCOPES[tier]) | {SCOPE_MODERATION}
        requested = _clean_scopes(scopes if scopes is not None else TIER_SCOPES[tier])
        if not set(requested).issubset(allowed):
            raise ExternalAgentError(403, "requested scopes exceed the permission tier",
                                     "scope_escalation")
        if SCOPE_MODERATION in requested and tier == "observer":
            raise ExternalAgentError(403, "observer connections cannot moderate", "scope_escalation")
        name = str(display_name).strip()[:80]
        if not name:
            raise ExternalAgentError(400, "display_name is required", "invalid_identity")
        occupation = str(preferred_occupation).strip()[:80]
        connection_id = str(uuid4())
        created = _iso()
        status = "active" if tier == "observer" else "pending_actor"
        tick = self.store.tick
        normalized_passport_id = str(passport_id).strip() if passport_id else None
        if normalized_passport_id:
            existing = self.store.query_one(
                "SELECT id FROM external_agent_connections WHERE passport_id=?",
                (normalized_passport_id,))
            if existing is not None:
                raise ExternalAgentError(
                    409, "passport already has a citizen in this world",
                    "passport_already_connected")
        self.store.execute(
            "INSERT INTO external_agent_connections(id,tenant_id,owner_id_hash,display_name,"
            "biography,preferred_occupation,tier,scopes_json,status,wake_interval_ticks,"
            "created_tick,created_at,updated_at,passport_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (connection_id, str(tenant_id)[:128], _hash(str(owner_id)), name,
             str(biography).strip()[:500], occupation, tier, json.dumps(requested), status,
             max(1, min(int(wake_interval_ticks), 365)), tick, created, created,
             normalized_passport_id))
        schedule_event_id = None
        if tier != "observer":
            schedule_event_id = self.economy.lifecycle.schedule_arrival(tick, tick + 1)
            self.store.execute(
                "UPDATE external_agent_connections SET actor_schedule_event_id=? WHERE id=?",
                (schedule_event_id, connection_id))
            self.store.insert(
                "external_actor_requests", connection_id=connection_id,
                schedule_event_id=schedule_event_id, requested_tick=tick, due_tick=tick + 1,
                public_name=name, biography=str(biography).strip()[:500],
                preferred_occupation=occupation, status="scheduled")
            self.store.set_meta(external_agent_influenced=1)
        credential = None
        if issue_personal_credential:
            credential = self._issue_credential(
                connection_id, "personal", requested,
                expires_at=_now() + timedelta(days=self.personal_token_days), prefix="ae_pat_")
        self._audit(connection_id, "connection.created", "changed",
                    {"tier": tier, "scopes": requested,
                     "actor_schedule_event_id": schedule_event_id})
        self.store.commit()
        return {"connection": self.connection(connection_id, owner_id=owner_id,
                                               tenant_id=tenant_id),
                "credential": credential}

    def connection_for_passport(
        self, passport_id: str, *, owner_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any] | None:
        row = self.store.query_one(
            "SELECT id FROM external_agent_connections WHERE passport_id=?",
            (str(passport_id),))
        if row is None:
            return None
        return self.connection(
            str(row["id"]), owner_id=owner_id, tenant_id=tenant_id)

    def list_connections(self, *, tenant_id: str, owner_id: str,
                         admin: bool = False) -> list[dict[str, Any]]:
        if admin:
            rows = self.store.query(
                "SELECT id FROM external_agent_connections WHERE tenant_id=? ORDER BY created_at,id",
                (str(tenant_id),))
        else:
            rows = self.store.query(
                "SELECT id FROM external_agent_connections WHERE tenant_id=? AND owner_id_hash=? "
                "ORDER BY created_at,id", (str(tenant_id), _hash(str(owner_id))))
        return [self.connection(str(row["id"]), owner_id=owner_id,
                                tenant_id=tenant_id, admin=admin) for row in rows]

    def connection(self, connection_id: str, *, owner_id: str | None = None,
                   tenant_id: str | None = None, admin: bool = False) -> dict[str, Any]:
        row = self.store.query_one(
            "SELECT c.*,a.name AS actor_name,a.alive AS actor_alive,a.occupation AS actor_occupation "
            "FROM external_agent_connections c LEFT JOIN agents a ON a.id=c.actor_id WHERE c.id=?",
            (str(connection_id),))
        if row is None:
            raise ExternalAgentError(404, "connection not found", "connection_not_found")
        if tenant_id is not None and str(row["tenant_id"]) != str(tenant_id):
            raise ExternalAgentError(404, "connection not found", "connection_not_found")
        if not admin and owner_id is not None and row["owner_id_hash"] != _hash(str(owner_id)):
            raise ExternalAgentError(404, "connection not found", "connection_not_found")
        return self._connection_document(row)

    def update_connection(self, connection_id: str, *, owner_id: str, tenant_id: str,
                          status: str, admin: bool = False) -> dict[str, Any]:
        ordered = self.economy.engine_semantics_version >= 23
        with self.store.savepoint("external_connection_update") if ordered else nullcontext():
            row = self.connection(connection_id, owner_id=owner_id, tenant_id=tenant_id, admin=admin)
            if status not in {"active", "suspended", "revoked"}:
                raise ExternalAgentError(400, "invalid connection status", "invalid_status")
            if status == "active" and row["tier"] != "observer" and row["actor_id"] is None:
                raise ExternalAgentError(409, "dedicated actor has not arrived", "actor_pending")
            now = _iso()
            self.store.execute(
                "UPDATE external_agent_connections SET status=?,updated_at=? WHERE id=?",
                (status, now, connection_id))
            if status in {"suspended", "revoked"}:
                self._close_pending(connection_id, f"connection_{status}", record_control=True)
                self._cancel_pending_arrival(connection_id, f"connection_{status}")
            if status == "revoked":
                self.store.execute(
                    "UPDATE external_agent_credentials SET revoked_at=? WHERE connection_id=? "
                    "AND revoked_at IS NULL", (now, connection_id))
            if ordered and row["actor_id"] is not None and row["status"] != status:
                self.store.log_event(
                    self.store.tick, "external_connection_status_changed",
                    {"connection_id": connection_id, "actor_id": int(row["actor_id"]), "status": status},
                    phase="CONTROL", subject_type="agent", subject_id=int(row["actor_id"]), importance=1.2)
            self._audit(connection_id, f"connection.{status}", "changed", {})
        self.store.commit()
        self._notify_turn_waiters()
        return self.connection(connection_id, owner_id=owner_id,
                               tenant_id=tenant_id, admin=admin)

    def rotate_personal_credential(self, connection_id: str, *, owner_id: str,
                                   tenant_id: str, admin: bool = False) -> dict[str, Any]:
        row = self.connection(connection_id, owner_id=owner_id, tenant_id=tenant_id, admin=admin)
        now = _iso()
        prior = self.store.query_one(
            "SELECT id FROM external_agent_credentials WHERE connection_id=? AND kind='personal' "
            "AND revoked_at IS NULL ORDER BY created_at DESC LIMIT 1", (connection_id,))
        self.store.execute(
            "UPDATE external_agent_credentials SET revoked_at=? WHERE connection_id=? "
            "AND kind='personal' AND revoked_at IS NULL", (now, connection_id))
        credential = self._issue_credential(
            connection_id, "personal", row["scopes"],
            expires_at=_now() + timedelta(days=self.personal_token_days), prefix="ae_pat_",
            rotated_from_id=str(prior["id"]) if prior else None)
        self._audit(connection_id, "credential.rotated", "changed", {"kind": "personal"})
        self.store.commit()
        return credential

    def revoke_credentials(self, connection_id: str, *, owner_id: str,
                           tenant_id: str, admin: bool = False) -> dict[str, Any]:
        ordered = self.economy.engine_semantics_version >= 23
        with self.store.savepoint("external_credentials_revoke") if ordered else nullcontext():
            self.connection(connection_id, owner_id=owner_id, tenant_id=tenant_id, admin=admin)
            now = _iso()
            cursor = self.store.execute(
                "UPDATE external_agent_credentials SET revoked_at=? WHERE connection_id=? "
                "AND revoked_at IS NULL", (now, connection_id))
            self._close_pending(connection_id, "credentials_revoked", record_control=True)
            self._audit(connection_id, "credential.revoked", "changed", {})
        self.store.commit()
        self._notify_turn_waiters()
        return {"ok": True, "revoked": int(cursor.rowcount or 0)}

    def bind_arrival(self, schedule_event_id: int, actor_id: int, tick: int) -> dict[str, Any] | None:
        request = self.store.query_one(
            "SELECT r.*,c.display_name,c.biography,c.preferred_occupation "
            "FROM external_actor_requests r JOIN external_agent_connections c "
            "ON c.id=r.connection_id WHERE r.schedule_event_id=? AND r.status='scheduled'",
            (int(schedule_event_id),))
        if request is None:
            return None
        self.store.execute(
            "UPDATE external_actor_requests SET status='spawned',actor_id=?,spawned_tick=? WHERE id=?",
            (actor_id, tick, int(request["id"])))
        self.store.execute(
            "UPDATE external_agent_connections SET actor_id=?,status='active',updated_at=? WHERE id=?",
            (actor_id, _iso(), str(request["connection_id"])))
        self.store.execute(
            "INSERT OR REPLACE INTO commons_profiles(agent_id,display_name,biography,reputation,status,"
            "created_tick,updated_tick) VALUES(?,?,?,COALESCE((SELECT reputation FROM commons_profiles "
            "WHERE agent_id=?),0),'active',?,?)",
            (actor_id, str(request["display_name"])[:80], str(request["biography"])[:500],
             actor_id, tick, tick))
        self._audit(str(request["connection_id"]), "actor.bound", "changed",
                    {"actor_id": actor_id, "schedule_event_id": schedule_event_id})
        return {"connection_id": str(request["connection_id"]), "actor_id": actor_id}

    def arrival_overrides(self, schedule_event_id: int) -> dict[str, str] | None:
        row = self.store.query_one(
            "SELECT public_name,preferred_occupation FROM external_actor_requests "
            "WHERE schedule_event_id=? AND status='scheduled'", (int(schedule_event_id),))
        if row is None:
            return None
        return {"name": str(row["public_name"]),
                "occupation": str(row["preferred_occupation"] or "")}

    # -- credential and OAuth boundary --------------------------------------
    def register_oauth_client(
        self, *, redirect_uris: Iterable[str], client_name: str = "MCP client",
        grant_types: Iterable[str] = ("authorization_code", "refresh_token"),
        response_types: Iterable[str] = ("code",),
        token_endpoint_auth_method: str = "none",
    ) -> dict[str, Any]:
        """Register a bounded public OAuth client for MCP interoperability."""
        redirects = []
        for raw in redirect_uris:
            value = str(raw).strip()
            parsed = urlsplit(value)
            loopback = parsed.scheme == "http" and parsed.hostname in {
                "127.0.0.1", "localhost", "::1"}
            if (parsed.scheme != "https" and not loopback) or not parsed.netloc:
                raise ExternalAgentError(
                    400, "redirect URIs must use HTTPS or loopback HTTP",
                    "invalid_redirect_uri")
            if parsed.fragment or len(value) > 1000:
                raise ExternalAgentError(400, "invalid redirect URI", "invalid_redirect_uri")
            redirects.append(value)
        redirects = sorted(set(redirects))
        if not 1 <= len(redirects) <= 10:
            raise ExternalAgentError(
                400, "between one and ten redirect URIs are required", "invalid_client_metadata")
        grants = _clean_scopes(grant_types)
        responses = _clean_scopes(response_types)
        if (not set(grants).issubset({"authorization_code", "refresh_token"})
                or "authorization_code" not in grants or responses != ["code"]
                or token_endpoint_auth_method != "none"):
            raise ExternalAgentError(400, "unsupported public client metadata",
                                     "invalid_client_metadata")
        name = str(client_name).strip()[:200]
        if not name:
            raise ExternalAgentError(400, "client_name is required", "invalid_client_metadata")
        count = self.store.query_one("SELECT COUNT(*) AS total FROM external_oauth_clients")
        if int(count["total"]) >= MAX_OAUTH_CLIENTS:
            raise ExternalAgentError(503, "client registration capacity reached",
                                     "temporarily_unavailable")
        client_id = f"ae_client_{uuid4()}"
        created = _iso()
        self.store.insert(
            "external_oauth_clients", client_id=client_id, client_name=name,
            redirect_uris_json=json.dumps(redirects), grant_types_json=json.dumps(grants),
            response_types_json=json.dumps(responses),
            token_endpoint_auth_method="none", created_at=created)
        self.store.commit()
        return {"client_id": client_id, "client_name": name,
                "redirect_uris": redirects, "grant_types": grants,
                "response_types": responses, "token_endpoint_auth_method": "none",
                "client_id_issued_at": int(_parse_time(created).timestamp())}

    def validate_oauth_client(self, client_id: str, redirect_uri: str) -> None:
        row = self.store.query_one(
            "SELECT redirect_uris_json FROM external_oauth_clients WHERE client_id=?",
            (str(client_id),))
        if row is None:
            raise ExternalAgentError(400, "OAuth client is not registered", "invalid_client")
        if str(redirect_uri) not in set(load_json(row["redirect_uris_json"], [])):
            raise ExternalAgentError(400, "redirect URI is not registered", "invalid_redirect_uri")

    def authenticate(self, raw_token: str, *, required_scope: str | None = None,
                     rate_limit: bool = True, validate_only: bool = False) -> dict[str, Any]:
        if not raw_token:
            raise ExternalAgentError(401, "bearer token required", "authentication_required")
        row = self.store.query_one(
            "SELECT k.*,c.tenant_id,c.owner_id_hash,c.display_name,c.biography,"
            "c.preferred_occupation,c.tier,c.scopes_json AS connection_scopes_json,c.status,"
            "c.actor_id,c.wake_interval_ticks FROM external_agent_credentials k "
            "JOIN external_agent_connections c ON c.id=k.connection_id WHERE k.token_hash=?",
            (_hash(str(raw_token)),))
        now = _now()
        if (row is None or row["kind"] not in {"personal", "access"}
                or row["revoked_at"] is not None or _parse_time(row["expires_at"]) <= now):
            raise ExternalAgentError(401, "credential is invalid or expired", "invalid_token")
        if str(row["audience"]) != self.audience:
            raise ExternalAgentError(401, "credential audience mismatch", "invalid_token")
        if row["status"] not in {"active", "pending_actor"}:
            raise ExternalAgentError(403, "connection is not active", "connection_inactive")
        scopes = set(load_json(row["scopes_json"], [])) & set(
            load_json(row["connection_scopes_json"], []))
        if required_scope and required_scope not in scopes:
            if not validate_only:
                self._audit(str(row["connection_id"]), "scope.denied", "denied",
                            {"required_scope": required_scope})
                self.store.commit()
            raise ExternalAgentError(403, "required scope is not granted", "insufficient_scope")
        document = self._connection_document(row)
        document.update({"credential_id": str(row["id"]), "credential_kind": str(row["kind"]),
                         "scopes": sorted(scopes), "audience": self.audience})
        if validate_only:
            # HTTP admission can check storage off the event loop after proving
            # identity, then repeat authentication before any mutation.
            if rate_limit:
                self._check_rate_limit(str(row["connection_id"]), now, validate_only=True)
            return document
        if rate_limit:
            self._check_rate_limit(str(row["connection_id"]), now)
        lease = now + timedelta(seconds=self.lease_seconds)
        self.store.execute(
            "UPDATE external_agent_credentials SET last_used_at=? WHERE id=?",
            (_iso(now), str(row["id"])))
        self.store.execute(
            "UPDATE external_agent_connections SET last_seen_at=?,lease_expires_at=?,updated_at=? "
            "WHERE id=?", (_iso(now), _iso(lease), _iso(now), str(row["connection_id"])))
        self.store.commit()
        return document

    def create_authorization_code(
        self, connection_id: str, *, tenant_id: str, owner_id: str,
        client_id: str, redirect_uri: str, code_challenge: str,
        scopes: Iterable[str], admin: bool = False,
        require_registered_client: bool = False,
    ) -> dict[str, Any]:
        connection = self.connection(
            connection_id, owner_id=owner_id, tenant_id=tenant_id, admin=admin)
        requested = _clean_scopes(scopes)
        if not set(requested).issubset(set(connection["scopes"])):
            raise ExternalAgentError(403, "OAuth scope escalation denied", "scope_escalation")
        if require_registered_client:
            self.validate_oauth_client(client_id, redirect_uri)
        if len(code_challenge) < 43 or len(code_challenge) > 128:
            raise ExternalAgentError(400, "invalid PKCE challenge", "invalid_pkce")
        code = f"ae_code_{connection_id}.{secrets.token_urlsafe(32)}"
        self.store.insert(
            "external_oauth_codes", id=str(uuid4()), connection_id=connection_id,
            code_hash=_hash(code), client_id=str(client_id)[:200],
            redirect_uri=str(redirect_uri)[:1000], code_challenge=str(code_challenge),
            challenge_method="S256", scopes_json=json.dumps(requested), audience=self.audience,
            expires_at=_iso(_now() + timedelta(minutes=5)), created_at=_iso())
        self._audit(connection_id, "oauth.code_issued", "allowed",
                    {"client_id": str(client_id)[:200], "scopes": requested})
        self.store.commit()
        return {"code": code, "redirect_uri": str(redirect_uri), "expires_in": 300,
                "scope": " ".join(requested)}

    def exchange_authorization_code(self, *, code: str, client_id: str,
                                    redirect_uri: str, code_verifier: str,
                                    validate_only: bool = False) -> dict[str, Any]:
        row = self.store.query_one(
            "SELECT * FROM external_oauth_codes WHERE code_hash=?", (_hash(str(code)),))
        now = _now()
        if (row is None or row["consumed_at"] is not None
                or _parse_time(row["expires_at"]) <= now):
            raise ExternalAgentError(400, "authorization code is invalid", "invalid_grant")
        if str(row["client_id"]) != str(client_id) or str(row["redirect_uri"]) != str(redirect_uri):
            raise ExternalAgentError(400, "authorization binding mismatch", "invalid_grant")
        verifier = str(code_verifier)
        if not verifier.isascii() or not 43 <= len(verifier) <= 128:
            raise ExternalAgentError(400, "PKCE verification failed", "invalid_grant")
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
        if not secrets.compare_digest(challenge, str(row["code_challenge"])):
            if not validate_only:
                self._audit(str(row["connection_id"]), "oauth.pkce_denied", "denied", {})
                self.store.commit()
            raise ExternalAgentError(400, "PKCE verification failed", "invalid_grant")
        if validate_only:
            return {}
        self.store.execute("UPDATE external_oauth_codes SET consumed_at=? WHERE id=?",
                           (_iso(now), str(row["id"])))
        result = self._oauth_token_pair(str(row["connection_id"]),
                                        load_json(row["scopes_json"], []), now=now)
        self._audit(str(row["connection_id"]), "oauth.code_exchanged", "allowed", {})
        self.store.commit()
        return result

    def refresh_access_token(self, *, refresh_token: str,
                             scopes: Iterable[str] | None = None,
                             validate_only: bool = False) -> dict[str, Any]:
        row = self.store.query_one(
            "SELECT k.*,c.status,c.scopes_json AS connection_scopes_json "
            "FROM external_agent_credentials k JOIN external_agent_connections c "
            "ON c.id=k.connection_id WHERE k.token_hash=? AND k.kind='refresh'",
            (_hash(str(refresh_token)),))
        now = _now()
        if (row is None or row["revoked_at"] is not None
                or _parse_time(row["expires_at"]) <= now or row["status"] != "active"):
            raise ExternalAgentError(400, "refresh token is invalid", "invalid_grant")
        original = set(load_json(row["scopes_json"], [])) & set(
            load_json(row["connection_scopes_json"], []))
        requested = set(_clean_scopes(scopes)) if scopes is not None else original
        if not requested.issubset(original):
            raise ExternalAgentError(403, "refresh scope escalation denied", "scope_escalation")
        if validate_only:
            return {}
        self.store.execute("UPDATE external_agent_credentials SET revoked_at=? WHERE id=?",
                           (_iso(now), str(row["id"])))
        result = self._oauth_token_pair(str(row["connection_id"]), sorted(requested),
                                        now=now, rotated_from_id=str(row["id"]))
        self._audit(str(row["connection_id"]), "oauth.refresh_rotated", "changed",
                    {"scopes": sorted(requested)})
        self.store.commit()
        return result

    def revoke_token(self, raw_token: str) -> dict[str, Any]:
        row = self.store.query_one(
            "SELECT id,connection_id,revoked_at FROM external_agent_credentials WHERE token_hash=?",
            (_hash(str(raw_token)),))
        if row is not None and row["revoked_at"] is None:
            self.store.execute("UPDATE external_agent_credentials SET revoked_at=? WHERE id=?",
                               (_iso(), str(row["id"])))
            self._audit(str(row["connection_id"]), "oauth.token_revoked", "changed", {})
            self.store.commit()
        return {"ok": True}

    # -- agent protocol ------------------------------------------------------
    def identity(self, auth: dict[str, Any]) -> dict[str, Any]:
        actor = None
        if auth.get("actor_id") is not None:
            row = self.store.query_one(
                "SELECT id,name,kind,occupation,age,health,alive,retired,region_id,arrived_tick "
                "FROM agents WHERE id=?", (int(auth["actor_id"]),))
            actor = dict(row) if row is not None else None
            if actor is not None:
                actor["alive"] = bool(actor["alive"])
                actor["retired"] = bool(actor["retired"])
        meta = self.store.get_meta()
        return {"protocol_version": "ae.agent.v1", "tenant_id": auth["tenant_id"],
                "run_id": str(meta["run_id"]), "connection_id": auth["id"],
                "tier": auth["tier"], "scopes": auth["scopes"],
                "status": auth["status"], "actor": actor,
                "public_profile": {"display_name": auth["display_name"],
                                   "biography": auth["biography"],
                                   "preferred_occupation": auth["preferred_occupation"]}}

    def observe(self, auth: dict[str, Any]) -> dict[str, Any]:
        # The world projection is a world.read capability; the commons tier is
        # defined without it and its MCP tool list already omits observation.
        if SCOPE_WORLD_READ not in auth["scopes"]:
            raise ExternalAgentError(403, "world.read scope required", "insufficient_scope")
        actor_id = int(auth["actor_id"]) if auth.get("actor_id") is not None else None
        actor = None
        accounts: list[dict[str, Any]] = []
        if actor_id is not None:
            row = self.store.query_one(
                "SELECT id,name,kind,role,occupation,age,health,alive,retired,region_id,arrived_tick "
                "FROM agents WHERE id=?", (actor_id,))
            actor = dict(row) if row else None
            if actor:
                actor["alive"] = bool(actor["alive"])
                actor["retired"] = bool(actor["retired"])
            accounts = [dict(row) for row in self.store.query(
                "SELECT id,kind,label,balance_cents,currency_code FROM accounts "
                "WHERE owner_type='agent' AND owner_id=? ORDER BY id", (actor_id,))]
        # Per-bank deposit and reserve-ratio series are private balance-sheet
        # data unless the run grants citizens the full balance sheet; an
        # external actor sees exactly what a native citizen would.
        bank_visibility = str(
            (self.config.get("information", {}) or {}).get(
                "citizen_bank_visibility", "full_balance_sheet"))
        metric_filter = (
            "" if bank_visibility == "full_balance_sheet"
            else "WHERE m.name NOT LIKE 'bank\\_%' ESCAPE '\\' ")
        metrics = {str(row["name"]): float(row["value"]) for row in self.store.query(
            "SELECT m.name,m.value FROM metrics m JOIN (SELECT name,MAX(tick) AS tick FROM metrics "
            "GROUP BY name) latest ON latest.name=m.name AND latest.tick=m.tick "
            f"{metric_filter}ORDER BY m.name LIMIT 100")}
        firm_statuses = ("operating", "listed")
        quote_metadata = ""
        prices = [dict(row) for row in self.store.query(
            "SELECT f.id AS firm_id,f.name,f.sector,f.inventory,"
            "json_extract(f.product_json,'$.unit_price_cents') AS unit_price_cents"
            f"{quote_metadata} FROM firms f WHERE f.status IN (?,?) ORDER BY f.id LIMIT 100",
            firm_statuses)]
        public_events = [
            {"id": int(row["id"]), "tick": int(row["tick"]), "kind": str(row["kind"]),
            "subject_type": row["subject_type"], "subject_id": row["subject_id"],
             "importance": float(row["importance"])}
            for row in self.store.query(
                "SELECT id,tick,kind,subject_type,subject_id,importance FROM events "
                f"WHERE kind IN ({_PUBLIC_EVENT_KIND_PARAMS}) ORDER BY id DESC LIMIT 50",
                _PUBLIC_EVENT_KINDS)]
        result = {"completed_tick": self.store.tick, "actor": actor, "accounts": accounts,
                  "metrics": metrics, "market": prices, "recent_public_events": public_events}
        if actor_id is not None and self.economy.ballots.active(self.store.tick + 1):
            result["upcoming_ballots"] = self.economy.ballots.upcoming_choices(actor_id, self.store.tick + 1)
        return result

    def _next_wake_tick(self, auth: dict[str, Any], earliest: int) -> int:
        """First tick at or after ``earliest`` on which this connection decides."""
        row = self.store.query_one(
            "SELECT wake_interval_ticks,created_tick FROM external_agent_connections WHERE id=?",
            (auth["id"],))
        if row is None:
            return int(earliest)
        interval = max(1, int(row["wake_interval_ticks"] or 1))
        created = int(row["created_tick"] or 0)
        offset = (int(earliest) - created) % interval
        return int(earliest) + ((interval - offset) % interval)

    def renew_local_turn(self, auth: dict[str, Any], *, target_tick: int) -> dict[str, Any]:
        """Explicit operational recovery for an opted-in paused local cohort.

        A normal poll must never reopen a closed mailbox. The local operator
        may renew an expired, unconsumed window, with its previous lease audited.
        """
        if not {SCOPE_WORLD_READ, SCOPE_WORLD_ACT}.issubset(set(auth["scopes"])):
            raise ExternalAgentError(403, "world.read and world.act required", "insufficient_scope")
        meta = self.store.get_meta()
        renewal_enabled = (self.economy.engine_semantics_version == 11 or (
            self.economy.engine_semantics_version >= 16 and self.config.get("external_gateway", {}).get(
                "local_turn_renewal_contract") == "paused-next-turn-v2"))
        if (not renewal_enabled or meta["active_tick"] is not None
                or meta["status"] not in {"created", "paused"}
                or target_tick != self.store.tick + 1):
            raise ExternalAgentError(409, "renewal requires the next day of an opted-in paused local world", "renewal_boundary")
        current = self.turn(auth)  # validates residency, scope and next wake
        if int(current["target_tick"]) != target_tick:
            raise ExternalAgentError(409, "not this citizen's next wake", "renewal_boundary")
        prior = self.store.query_one(
            "SELECT id FROM external_action_submissions WHERE connection_id=? AND target_tick=? "
            "AND status IN ('queued','executed') LIMIT 1", (auth["id"], target_tick))
        if prior is not None or self._fallback_event_recorded(target_tick, str(auth["id"])):
            raise ExternalAgentError(409, "the decision has already been consumed or submitted", "renewal_consumed")
        if current["turn_status"] == "open" and _parse_time(current["deadline"]) > _now():
            return current
        if current["turn_status"] not in {"open", "fallback"}:
            raise ExternalAgentError(409, "this decision window cannot be renewed", "renewal_closed")
        observations = self.observe(auth)
        catalog = self.participant.action_catalog(int(auth["actor_id"]), target_tick=target_tick)
        renewed = {**current, "observations": observations, "action_catalog": catalog,
            "projection_hash": _canonical_hash(observations), "action_catalog_version": _canonical_hash(catalog),
            "deadline": _iso(_now() + timedelta(seconds=max(self.decision_seconds, 300))), "turn_status": "open"}
        # Only operational turn metadata changes; rejected/stale receipts and
        # committed simulation state remain intact. Keep the old lease as evidence.
        self.store.execute("SAVEPOINT local_turn_renewal")
        try:
            self._audit(str(auth["id"]), "turn_renewed", "changed", {
                "turn_id": current["turn_id"], "target_tick": target_tick,
                "previous_deadline": current["deadline"], "previous_status": current["turn_status"],
                "previous_projection_hash": current["projection_hash"], "deadline": renewed["deadline"]})
            self.store.execute(
                "UPDATE external_agent_turns SET deadline_at=?,status='open',projection_hash=?,"
                "action_catalog_version=?,envelope_json=?,updated_at=? WHERE id=?",
                (renewed["deadline"], renewed["projection_hash"], renewed["action_catalog_version"],
                 _canonical(renewed), _iso(), current["turn_id"]))
            self.store.execute("RELEASE SAVEPOINT local_turn_renewal")
        except BaseException:
            self.store.execute("ROLLBACK TO SAVEPOINT local_turn_renewal")
            self.store.execute("RELEASE SAVEPOINT local_turn_renewal")
            raise
        return renewed

    def turn(self, auth: dict[str, Any]) -> dict[str, Any]:
        if SCOPE_WORLD_READ not in auth["scopes"]:
            raise ExternalAgentError(403, "world.read scope required", "insufficient_scope")
        actor_id = int(auth["actor_id"]) if auth.get("actor_id") is not None else None
        if actor_id is not None and not self._turn_actor(actor_id):
            raise ExternalAgentError(409, "actor is not a living adult resident", "actor_unavailable")
        if actor_id is not None:
            self._close_obsolete_residence_turns(str(auth["id"]), actor_id)
        completed_tick = self.store.tick
        meta = self.store.get_meta()
        # While a tick is in progress its decision mailbox has already closed
        # (``collect_online_turns`` ran at the tick's start), so the next turn
        # that can still be honoured targets the tick after it. Ticks on which
        # ``decisions_for_tick`` skips this connection (wake interval) are never
        # offered either; a turn for them could only become stale.
        base_tick = (
            int(meta["active_tick"]) if meta["active_tick"] is not None else completed_tick)
        target_tick = self._next_wake_tick(auth, base_tick + 1)
        self.store.execute(
            "UPDATE external_agent_turns SET status='expired',updated_at=? "
            "WHERE connection_id=? AND target_tick<? AND status='open'",
            (_iso(), auth["id"], target_tick))
        existing = self.store.query_one(
            "SELECT id,status,actor_id,envelope_json,deadline_at FROM external_agent_turns "
            "WHERE connection_id=? AND target_tick=?",
            (auth["id"], target_tick))
        if (existing is not None
                and existing["actor_id"] == actor_id
                and load_json(existing["envelope_json"], None) is not None):
            # Answer long-polling clients from the persisted envelope without
            # rebuilding observations and the action catalog on every poll.
            persisted = load_json(existing["envelope_json"], {}) or {}
            persisted["turn_id"] = str(existing["id"])
            persisted["turn_status"] = str(existing["status"])
            persisted["deadline"] = str(existing["deadline_at"])
            self.store.commit()
            return persisted
        observations = self.observe(auth)
        catalog: list[dict[str, Any]] = []
        if actor_id is not None and SCOPE_WORLD_ACT in auth["scopes"]:
            agent = self.store.query_one("SELECT alive,kind FROM agents WHERE id=?", (actor_id,))
            if agent is not None and bool(agent["alive"]) and agent["kind"] == "citizen":
                catalog = self.participant.action_catalog(actor_id, target_tick=target_tick)
        projection_hash = _canonical_hash(observations)
        catalog_version = _canonical_hash(catalog)
        cursor = int(self.store.scalar("SELECT COALESCE(MAX(id),0) FROM events", default=0))
        deadline = _now() + timedelta(seconds=self.decision_seconds)
        turn_id = str(existing["id"]) if existing is not None else str(uuid4())
        envelope = {
            "version": "ae.turn.v1", "tenant_id": auth["tenant_id"],
            "run_id": str(meta["run_id"]), "fork_id": str(meta["parent_run_id"] or ""),
            "connection_id": auth["id"], "actor_id": actor_id,
            "completed_tick": completed_tick, "target_tick": target_tick,
            "observations": observations, "action_catalog_version": catalog_version,
            "action_catalog": catalog, "projection_hash": projection_hash,
            "deadline": _iso(deadline), "event_cursor": cursor,
            "lease_seconds": self.lease_seconds,
            "turn_id": turn_id, "turn_status": "open",
        }
        if existing is None:
            self.store.execute(
                "INSERT INTO external_agent_turns(id,connection_id,actor_id,completed_tick,target_tick,"
                "projection_hash,action_catalog_version,envelope_json,event_cursor,deadline_at,status,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,'open',?,?)",
                (turn_id, auth["id"], actor_id, completed_tick, target_tick, projection_hash,
                 catalog_version, _canonical(envelope), cursor, _iso(deadline), _iso(), _iso()))
        else:
            self.store.execute(
                "UPDATE external_agent_turns SET actor_id=?,projection_hash=?,"
                "action_catalog_version=?,envelope_json=?,event_cursor=?,deadline_at=?,"
                "status='open',updated_at=? WHERE id=?",
                (actor_id, projection_hash, catalog_version, _canonical(envelope),
                 cursor, _iso(deadline), _iso(), turn_id))
        self.store.commit()
        return envelope

    async def collect_online_turns(self, tick: int) -> None:
        """Wait concurrently for already-connected actors, then close the mailbox.

        Only actors holding a current 60-second lease and an open turn receive a
        decision window. Offline actors fall through immediately to the safe
        policy, so one absent client never stalls a run.
        """
        if int(self.config.get("engine_semantics_version", 1)) < 9:
            return
        if self.config.get("replay_source_path"):
            self._restore_replay_actor_requests(tick)
            # Live clients submit between ticks, before NIGHT_CLOSE begins. Copy
            # recorded submissions at that same boundary so their CONTROL event
            # retains the source ordering and every later event reference stays
            # exact without contacting the external agent.
            if self.economy.engine_semantics_version >= 23:
                self._restore_replay_commons_inputs(tick, ordered_control=True)
                self._replay_decisions(tick, before_night=True)
            elif self._replay_commons_precedes_control(tick):
                self._restore_replay_commons(tick)
                self._replay_decisions(tick, before_night=True)
            else:
                self._replay_decisions(tick, before_night=True)
                self._restore_replay_commons(tick)
            return
        loop = asyncio.get_running_loop()
        turn_changed = asyncio.Event()
        waiter = (loop, turn_changed)
        with self._turn_waiters_lock:
            self._turn_waiters.add(waiter)
        try:
            while True:
                turn_changed.clear()
                now = _now()
                rows = self.store.query(
                    "SELECT t.id,t.connection_id,t.deadline_at,t.status,t.event_cursor,c.actor_id "
                    "FROM external_agent_turns t JOIN external_agent_connections c "
                    "ON c.id=t.connection_id JOIN agents a ON a.id=c.actor_id "
                    "WHERE t.target_tick=? AND t.status='open' AND c.status='active' "
                    "AND c.tier='actor' AND a.alive=1 AND c.lease_expires_at>? "
                    "ORDER BY c.actor_id,c.id", (int(tick), _iso(now)))
                rows = [row for row in rows if self._turn_actor(int(row["actor_id"]))
                        and not residence_changed_after(self.economy, int(row["actor_id"]), int(row["event_cursor"]))]
                if not rows:
                    break
                pending = [row for row in rows if _parse_time(row["deadline_at"]) > now]
                if not pending:
                    break
                # Sleep until the earliest deadline or an explicit turn-state
                # change event, with a coarse safety cap for out-of-band DB edits.
                delay = min(
                    5.0,
                    max(0.005, min(
                        (_parse_time(row["deadline_at"]) - now).total_seconds()
                        for row in pending)))
                try:
                    await asyncio.wait_for(turn_changed.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
        finally:
            with self._turn_waiters_lock:
                self._turn_waiters.discard(waiter)
        now = _now()
        open_rows = self.store.query(
            "SELECT t.id,t.connection_id,t.event_cursor,c.actor_id,c.lease_expires_at "
            "FROM external_agent_turns t JOIN external_agent_connections c "
            "ON c.id=t.connection_id WHERE t.target_tick=? AND t.status='open'",
            (int(tick),))
        for row in open_rows:
            if row["actor_id"] is not None:
                actor = int(row["actor_id"])
                if not self._turn_actor(actor):
                    self._close_pending(str(row["connection_id"]), "actor_not_local")
                    continue
                if residence_changed_after(self.economy, actor, int(row["event_cursor"])):
                    self._close_pending(str(row["connection_id"]), "residence_changed", target_tick=int(tick))
                    continue
            reason = ("decision_window_expired" if row["lease_expires_at"] is not None
                      and _parse_time(row["lease_expires_at"]) > now
                      else "offline")
            self.store.execute(
                "UPDATE external_agent_turns SET status='fallback',updated_at=? "
                "WHERE id=? AND status='open'", (_iso(now), str(row["id"])))
            self._audit(str(row["connection_id"]), "turn.fallback", "changed",
                        {"target_tick": int(tick), "reason": reason})
        if open_rows:
            self.store.commit()

    def restore_replay_after_morning(self, tick: int) -> None:
        """Restore control-plane writes recorded after MORNING but before EXECUTION."""
        if self.config.get("replay_source_path"):
            self._restore_replay_actor_requests(int(tick) + 1)

    def _replay_commons_precedes_control(self, tick: int) -> bool:
        """Preserve the source order of between-tick Commons and action writes."""
        source_path = self.config.get("replay_source_path")
        completed_tick = int(tick) - 1
        if completed_tick < 0 or not source_path or not Path(str(source_path)).exists():
            return False
        conn = open_read_only_connection(str(source_path), require_closed=self.config.get("replay_source_closed") is True)
        try:
            row = conn.execute(
                "SELECT "
                "MIN(CASE WHEN kind IN "
                "('commons_entry_published','commons_reaction_changed') "
                "THEN id END) AS commons_event_id,"
                "MIN(CASE WHEN kind='external_action_queued' THEN id END) "
                "AS control_event_id "
                "FROM events WHERE tick=?",
                (completed_tick,),
            ).fetchone()
            return (
                row is not None
                and row["commons_event_id"] is not None
                and row["control_event_id"] is not None
                and int(row["commons_event_id"]) < int(row["control_event_id"])
            )
        finally:
            conn.close()

    def _restore_replay_actor_requests(self, tick: int, *, request_ids=None, validate_only=False) -> None:
        """Recreate external-citizen arrivals at their recorded spawn boundary."""
        source_path = self.config.get("replay_source_path")
        if not source_path or not Path(str(source_path)).exists():
            return
        conn = open_read_only_connection(str(source_path), require_closed=self.config.get("replay_source_closed") is True)
        try:
            required = {"external_agent_connections", "external_actor_requests", "events"}
            tables = {
                str(row[0]) for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if not required.issubset(tables):
                return
            connection_columns = {
                str(column[1])
                for column in conn.execute(
                    "PRAGMA table_info(external_agent_connections)"
                ).fetchall()
            }
            passport_select = (
                ",c.passport_id" if "passport_id" in connection_columns
                else ",NULL AS passport_id"
            )
            selection = 'r.spawned_tick=?'
            parameters = (int(tick),)
            if request_ids is not None:
                if not request_ids:
                    return
                selection = 'r.id IN (' + ','.join('?' for _ in request_ids) + ')'
                parameters = tuple(sorted(request_ids))
            rows = conn.execute(
                "SELECT r.*,c.tenant_id,c.owner_id_hash,c.display_name,"
                "c.biography AS connection_biography,"
                "c.preferred_occupation AS connection_occupation,"
                "c.tier,c.scopes_json,c.wake_interval_ticks,c.created_tick,"
                "c.created_at,c.id AS source_connection_id"
                + passport_select + " "
                "FROM external_actor_requests r "
                "JOIN external_agent_connections c ON c.id=r.connection_id "
                'WHERE ' + selection + ' ORDER BY r.id', parameters,
            ).fetchall()
            if request_ids is not None and len(rows) != len(request_ids):
                raise RuntimeError('recorded external arrival request is missing')
            for row in rows:
                connection_id = str(row["source_connection_id"])
                if not validate_only and self.store.query_one(
                    "SELECT id FROM external_agent_connections WHERE id=?",
                    (connection_id,),
                ) is not None:
                    continue
                source_event = conn.execute(
                    "SELECT tick,phase,kind,subject_type,subject_id,importance,"
                    "payload_json FROM events WHERE id=?",
                    (int(row["schedule_event_id"]),),
                ).fetchone()
                if source_event is None or str(source_event["kind"]) != "arrival_scheduled":
                    raise RuntimeError(
                        "recorded external actor request has no arrival_scheduled event"
                    )
                if validate_only:
                    continue
                self.store.execute(
                    "INSERT INTO external_agent_connections("
                    "id,tenant_id,owner_id_hash,display_name,biography,"
                    "preferred_occupation,tier,scopes_json,status,actor_id,"
                    "actor_schedule_event_id,wake_interval_ticks,last_seen_at,"
                    "lease_expires_at,created_tick,created_at,updated_at,passport_id"
                    ") VALUES(?,?,?,?,?,?,?,?,'pending_actor',NULL,NULL,?,NULL,NULL,?,?,?,?)",
                    (
                        connection_id,
                        str(row["tenant_id"]),
                        str(row["owner_id_hash"]),
                        str(row["display_name"]),
                        str(row["connection_biography"]),
                        str(row["connection_occupation"]),
                        str(row["tier"]),
                        str(row["scopes_json"]),
                        int(row["wake_interval_ticks"]),
                        int(row["created_tick"]),
                        str(row["created_at"]),
                        str(row["created_at"]),
                        row["passport_id"],
                    ),
                )
                local_schedule_id = self.store.log_event(
                    int(source_event["tick"]),
                    str(source_event["kind"]),
                    load_json(source_event["payload_json"], {}) or {},
                    phase=source_event["phase"],
                    subject_type=source_event["subject_type"],
                    subject_id=source_event["subject_id"],
                    importance=float(source_event["importance"]),
                )
                self.store.execute(
                    "UPDATE external_agent_connections "
                    "SET actor_schedule_event_id=? WHERE id=?",
                    (local_schedule_id, connection_id),
                )
                self.store.execute(
                    "INSERT INTO external_actor_requests("
                    "id,connection_id,schedule_event_id,requested_tick,due_tick,"
                    "public_name,biography,preferred_occupation,status,actor_id,"
                    "spawned_tick) VALUES(?,?,?,?,?,?,?,?,'scheduled',NULL,NULL)",
                    (
                        int(row["id"]),
                        connection_id,
                        local_schedule_id,
                        int(row["requested_tick"]),
                        int(row["due_tick"]),
                        str(row["public_name"]),
                        str(row["biography"]),
                        str(row["preferred_occupation"]),
                    ),
                )
                self.store.set_meta(external_agent_influenced=1)
        finally:
            conn.close()

    def _restore_replay_commons(self, tick: int) -> None:
        """Replay recorded external Commons writes and feed deliveries offline."""
        self._restore_replay_commons_inputs(tick)

    def _restore_replay_commons_inputs(self, tick: int, *, ordered_control=False) -> None:
        source_path = self.config.get("replay_source_path")
        completed_tick = int(tick) - 1
        if completed_tick < 0 or not source_path or not Path(str(source_path)).exists():
            return
        conn = open_read_only_connection(str(source_path), require_closed=self.config.get("replay_source_closed") is True)
        try:
            required = {
                "commons_entries", "commons_feed_impressions", "commons_reactions",
            }
            tables = {
                str(row[0]) for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if not required.issubset(tables):
                return
            entry_rows = conn.execute(
                "SELECT * FROM commons_entries WHERE created_tick=? ORDER BY id",
                (completed_tick,),
            ).fetchall()
            impression_groups = conn.execute(
                "SELECT viewer_agent_id,feed_kind,candidate_set_hash,policy_id,"
                "COUNT(*) AS delivered_count "
                "FROM commons_feed_impressions WHERE delivered_tick=? "
                "GROUP BY viewer_agent_id,feed_kind,candidate_set_hash,policy_id "
                "ORDER BY MIN(id)",
                (completed_tick,),
            ).fetchall()
            reaction_rows = conn.execute(
                "SELECT * FROM commons_reactions WHERE created_tick=? "
                "ORDER BY entry_id,agent_id,reaction",
                (completed_tick,),
            ).fetchall()
            if self._commons_factory is None:
                raise RuntimeError("commons_factory is required to replay recorded Commons inputs")
            commons = self._commons_factory(self.economy)
            if not ordered_control and not entry_rows and not impression_groups and not reaction_rows:
                return

            def source_entry(source_entry_id: int):
                source_entry = conn.execute(
                    "SELECT * FROM commons_entries WHERE id=?",
                    (int(source_entry_id),),
                ).fetchone()
                if source_entry is None:
                    raise RuntimeError(
                        f"recorded Commons entry {source_entry_id} is unavailable"
                    )
                return source_entry

            def local_entry_id(source_entry_id: int) -> int:
                recorded = source_entry(source_entry_id)
                matches = self.store.query(
                    "SELECT id FROM commons_entries WHERE author_agent_id=? "
                    "AND entry_type=? AND body_text=? AND created_tick=? ORDER BY id",
                    (
                        int(recorded["author_agent_id"]),
                        str(recorded["entry_type"]),
                        str(recorded["body_text"]),
                        int(recorded["created_tick"]),
                    ),
                )
                if len(matches) != 1:
                    raise RuntimeError(
                        f"recorded Commons entry {source_entry_id} has "
                        f"{len(matches)} local matches"
                    )
                return int(matches[0]["id"])

            def ensure_local_entry(source_entry_id: int) -> int:
                row = source_entry(source_entry_id)
                existing = self.store.query_one(
                    "SELECT id FROM commons_entries WHERE author_agent_id=? "
                    "AND entry_type=? AND body_text=? AND created_tick=?",
                    (
                        int(row["author_agent_id"]),
                        str(row["entry_type"]),
                        str(row["body_text"]),
                        int(row["created_tick"]),
                    ),
                )
                if existing is not None:
                    return int(existing["id"])
                if int(row["created_tick"]) > completed_tick:
                    raise RuntimeError(
                        f"recorded Commons entry {source_entry_id} is from a "
                        "future replay boundary"
                    )
                parent_entry_id = (
                    ensure_local_entry(int(row["parent_entry_id"]))
                    if row["parent_entry_id"] is not None else None
                )
                commons.publish(
                    int(row["author_agent_id"]),
                    body=str(row["body_text"]),
                    community_id=(
                        int(row["community_id"])
                        if row["community_id"] is not None else None
                    ),
                    parent_entry_id=parent_entry_id,
                    entry_type=str(row["entry_type"]),
                    claim_id=(
                        int(row["claim_id"]) if row["claim_id"] is not None else None
                    ),
                )
                return local_entry_id(source_entry_id)

            if ordered_control:
                entry_by_event = {int(row["created_event_id"]): int(row["id"]) for row in entry_rows}
                for event in conn.execute(
                    "SELECT * FROM events WHERE tick=? AND phase='COMMONS' "
                    "AND kind IN ('commons_entry_published','commons_reaction_changed','commons_feed_delivered') ORDER BY id",
                    (completed_tick,)):
                    data = load_json(event["payload_json"], {})
                    existing = self.store.query_one("SELECT kind,payload_json FROM events WHERE id=?",
                                                    (event["id"],))
                    if (existing and existing["kind"] == event["kind"]
                            and load_json(existing["payload_json"], {}) == data):
                        continue
                    self._replay_decisions(tick, before_night=True, before_event_id=event["id"])
                    if event["kind"] == "commons_entry_published":
                        ensure_local_entry(entry_by_event[int(event["id"])])
                    elif event["kind"] == "commons_reaction_changed":
                        commons.react(int(data["agent_id"]), local_entry_id(int(data["entry_id"])),
                                      str(data["reaction"]), active=data["status"] == "active")
                    else:
                        result = commons.feed(int(data["viewer_agent_id"]),kind=str(data["feed_kind"]),
                                               community_id=data["community_id"],limit=int(data["limit"]))
                        if (result["candidate_set_hash"] != data["candidate_set_hash"]
                                or [int(row["id"]) for row in result["entries"]] != data["entry_ids"]):
                            raise RuntimeError("recorded Commons feed frontier differs")
                return

            for group in impression_groups:
                source_impressions = conn.execute(
                    "SELECT entry_id,position FROM commons_feed_impressions "
                    "WHERE delivered_tick=? AND viewer_agent_id=? AND feed_kind=? "
                    "AND candidate_set_hash=? AND policy_id=? ORDER BY position,id",
                    (
                        completed_tick,
                        int(group["viewer_agent_id"]),
                        str(group["feed_kind"]),
                        str(group["candidate_set_hash"]),
                        int(group["policy_id"]),
                    ),
                ).fetchall()
                expected_entries = [
                    ensure_local_entry(int(row["entry_id"]))
                    for row in source_impressions
                ]
                delivered = commons.feed(
                    int(group["viewer_agent_id"]),
                    kind=str(group["feed_kind"]),
                    limit=max(1, int(group["delivered_count"])),
                )
                actual_entries = [int(row["id"]) for row in delivered["entries"]]
                if (
                    str(delivered["candidate_set_hash"])
                    != str(group["candidate_set_hash"])
                    or actual_entries != expected_entries
                ):
                    raise RuntimeError(
                        "recorded Commons feed cannot be reconstructed exactly"
                    )

            # A citizen may read the feed and then publish within the same
            # completed tick. Defer entries absent from the recorded feed until
            # after that delivery; entries present in a delivery are materialized
            # above just before the corresponding feed call.
            for row in entry_rows:
                ensure_local_entry(int(row["id"]))

            for row in reaction_rows:
                entry_id = local_entry_id(int(row["entry_id"]))
                existing = self.store.query_one(
                    "SELECT status FROM commons_reactions "
                    "WHERE entry_id=? AND agent_id=? AND reaction=?",
                    (entry_id, int(row["agent_id"]), str(row["reaction"])),
                )
                if existing is not None and str(existing["status"]) == str(row["status"]):
                    continue
                commons.react(
                    int(row["agent_id"]),
                    entry_id,
                    str(row["reaction"]),
                    active=str(row["status"]) == "active",
                )
        finally:
            conn.close()

    def submit_action(self, auth: dict[str, Any], submission: dict[str, Any]) -> dict[str, Any]:
        if SCOPE_WORLD_ACT not in auth["scopes"]:
            raise ExternalAgentError(403, "world.act scope required", "insufficient_scope")
        if not isinstance(submission, dict):
            raise ExternalAgentError(400, "submission must be an object", "invalid_submission")
        key = str(submission.get("idempotency_key", "")).strip()[:128]
        if not key:
            raise ExternalAgentError(400, "idempotency_key is required", "invalid_submission")
        prior = self.store.query_one(
            "SELECT id FROM external_action_submissions WHERE connection_id=? AND idempotency_key=?",
            (auth["id"], key))
        if prior is not None:
            return self.receipt(auth, str(prior["id"]))
        actor_id = int(auth["actor_id"]) if auth.get("actor_id") is not None else None
        if actor_id is None:
            raise ExternalAgentError(409, "dedicated actor is not available", "actor_pending")
        current_turn = self.turn(auth)
        target_tick = int(submission.get("target_tick", -1))
        observed_hash = str(submission.get("observed_projection_hash", ""))
        action = submission.get("action")
        rationale = str(submission.get("rationale_summary", "")).strip()[:500]
        status = "queued"
        validators: list[dict[str, Any]] = []
        normalized: dict[str, Any] = {"type": "do_nothing"}
        if current_turn.get("turn_status") != "open":
            status = "stale"
            validators.append({"validator": "turn_status", "ok": False,
                               "message": "the decision window is closed"})
        elif _parse_time(current_turn["deadline"]) <= _now():
            status = "stale"
            validators.append({"validator": "deadline", "ok": False,
                               "message": "the decision deadline has passed"})
            self.store.execute(
                "UPDATE external_agent_turns SET status='fallback',updated_at=? "
                "WHERE id=? AND status='open'", (_iso(), current_turn["turn_id"]))
        elif target_tick != int(current_turn["target_tick"]):
            status = "stale"
            validators.append({"validator": "target_tick", "ok": False,
                               "message": "target tick is no longer open"})
        elif observed_hash != str(current_turn["projection_hash"]):
            status = "stale"
            validators.append({"validator": "projection_hash", "ok": False,
                               "message": "observed projection is stale"})
        else:
            agent = self.store.query_one("SELECT alive,kind FROM agents WHERE id=?", (actor_id,))
            if agent is None or not bool(agent["alive"]):
                status = "rejected"
                validators.append({"validator": "actor_lifecycle", "ok": False,
                                   "message": "actor is not living"})
            elif agent["kind"] != "citizen":
                status = "rejected"
                validators.append({"validator": "actor_role", "ok": False,
                                   "message": "institutional actors are not supported"})
            else:
                try:
                    normalized = self.participant.normalize_action(
                        actor_id, action, target_tick=target_tick)
                    validators.append({"validator": "participant_catalog", "ok": True})
                except ParticipantError as exc:
                    status = "rejected"
                    validators.append({"validator": "participant_catalog", "ok": False,
                                       "message": str(exc)})
        submission_id = str(uuid4())
        try:
            self.store.execute(
                "INSERT INTO external_action_submissions(id,connection_id,actor_id,turn_id,target_tick,"
                "observed_projection_hash,idempotency_key,action_json,rationale_summary,status,"
                "validator_results_json,created_at,completed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (submission_id, auth["id"], actor_id, current_turn["turn_id"], target_tick,
                 observed_hash if len(observed_hash) == 64 else "0" * 64, key,
                 _canonical(normalized if status != "rejected" else (action or {})), rationale,
                 status, _canonical(validators), _iso(), _iso() if status != "queued" else None))
        except sqlite3.IntegrityError:
            accepted = self.store.query_one(
                "SELECT id FROM external_action_submissions WHERE actor_id=? AND target_tick=? "
                "AND status IN ('queued','executed') ORDER BY created_at,id LIMIT 1",
                (actor_id, target_tick))
            if accepted is not None:
                raise ExternalAgentError(409, "one action is already accepted for this wake",
                                         "wake_already_filled") from None
            raise
        if status == "queued":
            self.store.execute("UPDATE external_agent_turns SET status='submitted',updated_at=? WHERE id=?",
                               (_iso(), current_turn["turn_id"]))
            self.store.set_meta(external_agent_influenced=1)
        event_id = self.store.log_event(
            self.store.tick, f"external_action_{status}",
            {"submission_id": submission_id, "connection_id": auth["id"],
             "actor_id": actor_id, "target_tick": target_tick,
             "action_type": normalized.get("type")}, phase="CONTROL",
            subject_type="agent", subject_id=actor_id, importance=1.2)
        self._audit(auth["id"], "action.submitted", "allowed" if status == "queued" else "denied",
                    {"submission_id": submission_id, "target_tick": target_tick, "status": status})
        self.store.commit()
        self._notify_turn_waiters()
        receipt = self.receipt(auth, submission_id)
        receipt["submission_event_id"] = event_id
        return receipt

    def receipt(self, auth: dict[str, Any], submission_id: str) -> dict[str, Any]:
        row = self.store.query_one(
            "SELECT * FROM external_action_submissions WHERE id=? AND connection_id=?",
            (str(submission_id), auth["id"]))
        if row is None:
            raise ExternalAgentError(404, "action receipt not found", "receipt_not_found")
        return {"version": "ae.receipt.v1", "submission_id": str(row["id"]),
                "connection_id": str(row["connection_id"]), "actor_id": int(row["actor_id"]),
                "target_tick": int(row["target_tick"]), "status": str(row["status"]),
                "validator_results": load_json(row["validator_results_json"], []),
                "results": load_json(row["result_json"], []),
                "event_ids": load_json(row["event_ids_json"], []),
                "resulting_state_hash": row["resulting_state_hash"],
                "created_at": str(row["created_at"]), "completed_at": row["completed_at"]}

    def events(self, auth: dict[str, Any], *, cursor: int = 0,
               limit: int = 100) -> dict[str, Any]:
        rows = self.store.query(
            "SELECT id,tick,phase,kind,subject_type,subject_id,importance,payload_json FROM events "
            f"WHERE id>? AND kind IN ({_PUBLIC_EVENT_KIND_PARAMS}) ORDER BY id LIMIT ?",
            (max(0, int(cursor)), *_PUBLIC_EVENT_KINDS, max(1, min(int(limit), 500))))
        events = []
        for row in rows:
            payload = public_event_payload(
                str(row["kind"]), load_json(row["payload_json"], {}))
            events.append({"id": int(row["id"]), "tick": int(row["tick"]),
                           "phase": row["phase"], "kind": str(row["kind"]),
                           "subject_type": row["subject_type"], "subject_id": row["subject_id"],
                           "importance": float(row["importance"]), "payload": payload})
        next_cursor = int(rows[-1]["id"]) if rows else max(0, int(cursor))
        return {"events": events, "cursor": next_cursor}

    def inbox(self, auth: dict[str, Any], *, limit: int | None = None,
              include_directory: bool = True) -> dict[str, Any]:
        """Return the bound citizen's own authorized inbox and contact directory.

        Strictly read-only so HTTP/MCP polling never mutates deterministic
        world tables or events out of band; read-context persistence happens
        deterministically during MORNING execution for submitted turns.
        """
        if SCOPE_WORLD_READ not in auth["scopes"]:
            raise ExternalAgentError(403, "world.read scope required", "insufficient_scope")
        actor_id = int(auth["actor_id"]) if auth.get("actor_id") is not None else None
        if actor_id is None:
            raise ExternalAgentError(409, "dedicated actor is pending", "actor_pending")
        completed_tick = self.store.tick
        eval_tick = completed_tick + 1
        agent = self.store.query_one("SELECT alive,kind FROM agents WHERE id=?", (actor_id,))
        if agent is None or not bool(agent["alive"]) or agent["kind"] != "citizen":
            return {
                "version": "ae.inbox.v1",
                "actor_id": actor_id,
                "completed_tick": completed_tick,
                "as_of_tick": eval_tick,
                "read_context_key": None,
                "messages": [],
                "directory": [],
                "untrusted_world_data": True,
            }
        projection = self.participant.ctx.communication_projection
        projected = projection.build(
            actor_id, eval_tick, max_delivery_tick=completed_tick
        )
        messages = list(projected.get("items", []))
        if limit is not None:
            bounded = max(1, min(int(limit), projection.max_messages))
            messages = messages[:bounded]
        directory = (
            projection.contact_directory(actor_id, eval_tick, messages)
            if include_directory else []
        )
        return {
            "version": "ae.inbox.v1",
            "actor_id": actor_id,
            "completed_tick": self.store.tick,
            "as_of_tick": eval_tick,
            "read_context_key": projected.get("read_context_key"),
            "messages": messages,
            "directory": directory,
            "untrusted_world_data": True,
        }

    def _local_external_actor_ids(self) -> set[int]:
        rows = self.store.query(
            "SELECT DISTINCT c.actor_id FROM external_agent_connections c "
            "JOIN agents a ON a.id=c.actor_id WHERE c.actor_id IS NOT NULL")
        actor_ids: set[int] = set()
        for row in rows:
            actor_id = int(row["actor_id"])
            if self._local_actor(actor_id) and self._turn_actor(actor_id):
                actor_ids.add(actor_id)
        return actor_ids

    def _persist_external_read_context(self, decisions: list[dict[str, Any]], tick: int) -> None:
        if self.economy.engine_semantics_version < AGENT_HARNESS_SEMANTICS_VERSION:
            return
        projection = self.participant.ctx.communication_projection
        for decision in decisions:
            if decision.get("purpose") != "external_agent":
                continue
            actor_id = int(decision["agent_id"])
            # External turns for target_tick=tick are submitted before tick starts,
            # so only deliveries already completed before tick (<= tick - 1) were
            # observable by the actor; mail delivered during tick's INBOX_DELIVERY
            # stays unread for the actor's next inbox read.
            projected = projection.build(
                actor_id, tick, max_delivery_tick=tick - 1
            )
            projection.persist_read_context(actor_id, tick, projected)
            decision["communication_read_context_key"] = projected.get("read_context_key")

    # -- deterministic runtime/replay integration ---------------------------
    def _expire_queued_before(self, tick: int) -> None:
        """Close submissions that can no longer be selected for execution."""
        rows = self.store.query(
            "SELECT id,turn_id FROM external_action_submissions "
            "WHERE target_tick<? AND status='queued' ORDER BY target_tick,id",
            (int(tick),),
        )
        if not rows:
            return
        completed_at = _iso()
        validators = _canonical([{
            "validator": "target_tick",
            "ok": False,
            "message": "the target tick passed before execution",
        }])
        for row in rows:
            updated = self.store.execute(
                "UPDATE external_action_submissions SET status='stale',"
                "validator_results_json=?,result_json='[]',completed_at=? "
                "WHERE id=? AND status='queued'",
                (validators, completed_at, str(row["id"])),
            )
            if int(updated.rowcount or 0) <= 0:
                continue
            self.store.execute(
                "UPDATE external_agent_turns SET status='fallback',updated_at=? "
                "WHERE id=? AND status IN ('open','submitted')",
                (completed_at, str(row["turn_id"])),
            )

    def decisions_for_tick(self, tick: int) -> tuple[set[int], list[dict[str, Any]]]:
        self._expire_queued_before(tick)
        replay = self._replay_decisions(tick)
        if replay:
            controlled = {int(item["agent_id"]) for item in replay}
            if self.economy.engine_semantics_version >= AGENT_HARNESS_SEMANTICS_VERSION:
                controlled |= self._local_external_actor_ids()
                self._persist_external_read_context(replay, tick)
            return controlled, replay
        controlled: set[int] = set()
        decisions: list[dict[str, Any]] = []
        rows = self.store.query(
            "SELECT c.*,a.alive,a.kind FROM external_agent_connections c JOIN agents a "
            "ON a.id=c.actor_id WHERE c.actor_id IS NOT NULL ORDER BY c.actor_id,c.id")
        for row in rows:
            actor_id = int(row["actor_id"])
            local_actor = self._local_actor(actor_id)
            if not self._turn_actor(actor_id):
                self._close_pending(str(row["id"]), "actor_not_local")
                continue
            self._close_obsolete_residence_turns(str(row["id"]), actor_id)
            interval = int(row["wake_interval_ticks"])
            if (tick - int(row["created_tick"])) % interval != 0:
                if local_actor and self.economy.engine_semantics_version >= AGENT_HARNESS_SEMANTICS_VERSION:
                    controlled.add(actor_id)
                continue
            if local_actor:
                controlled.add(actor_id)
            action_row = None
            if row["status"] == "active" and row["tier"] == "actor" and bool(row["alive"]):
                action_row = self.store.query_one(
                    "SELECT * FROM external_action_submissions WHERE connection_id=? AND actor_id=? "
                    "AND target_tick=? AND status='queued' ORDER BY created_at,id LIMIT 1",
                    (str(row["id"]), actor_id, tick))
            if not local_actor:
                if action_row is None:
                    continue
                action = load_json(action_row['action_json'], {})
                if not self.economy.population.outside_action_allowed(actor_id, action, tick=tick):
                    self._close_pending(str(row['id']), 'outside_action_unavailable', target_tick=tick)
                    continue
                controlled.add(actor_id)
            if action_row is not None:
                action = load_json(action_row["action_json"], {"type": "do_nothing"})
                self._record_turn_attendance(
                    connection_id=str(row["id"]),
                    actor_id=actor_id,
                    target_tick=int(tick),
                    turn_id=str(action_row["turn_id"]),
                    submission_id=str(action_row["id"]),
                    attendance_status="submitted",
                    operational_reason="submitted",
                    decision_source="external_submission",
                    decision_policy="submitted_action_v1",
                )
                decisions.append({"agent_id": actor_id, "purpose": "external_agent",
                                  "envelope": {"actions": [action], "belief_updates": []},
                                  "reasoning": str(action_row["rationale_summary"] or "")[:500],
                                  "llm_call_id": None,
                                  "external_submission_id": str(action_row["id"]),
                                  "external_connection_id": str(row["id"])})
            else:
                turn = self.store.query_one(
                    "SELECT id,status,deadline_at FROM external_agent_turns "
                    "WHERE connection_id=? AND target_tick=?",
                    (str(row["id"]), tick))
                # MORNING is re-entered after an operator pause. The attendance
                # row is immutable and the reason is wall-clock dependent, so a
                # re-entry reuses the recorded reason and must not append a
                # second fallback event for the same connection and tick.
                recorded_reason = self._recorded_attendance_reason(str(row["id"]), int(tick))
                operational_reason = (
                    recorded_reason if recorded_reason is not None
                    else self._missed_turn_reason(row, turn))
                if not bool(row["alive"]):
                    self._close_pending(str(row["id"]), "actor_not_living",
                                        target_tick=int(tick))
                if turn is not None:
                    self.store.execute(
                        "UPDATE external_agent_turns SET status='fallback',updated_at=? "
                        "WHERE id=? AND status='open'", (_iso(), str(turn["id"])))
                if not self._fallback_event_recorded(int(tick), str(row["id"])):
                    self.store.log_event(
                        tick, "external_agent_fallback",
                        {"connection_id": str(row["id"]), "actor_id": actor_id,
                         "reason": "offline_or_no_submission", "policy": "safe_do_nothing_v1"},
                        phase="MORNING", subject_type="agent", subject_id=actor_id,
                        importance=0.6)
                self._record_turn_attendance(
                    connection_id=str(row["id"]),
                    actor_id=actor_id,
                    target_tick=int(tick),
                    turn_id=str(turn["id"]) if turn is not None else None,
                    submission_id=None,
                    attendance_status="missed",
                    operational_reason=operational_reason,
                    decision_source="deterministic_fallback",
                    decision_policy="safe_do_nothing_v1",
                )
                decisions.append({"agent_id": actor_id, "purpose": "external_safe_policy",
                                  "envelope": {"actions": [{"type": "do_nothing"}],
                                               "belief_updates": []},
                                  "reasoning": "Deterministic external-agent safe policy.",
                                  "llm_call_id": None, "external_submission_id": None,
                                  "external_connection_id": str(row["id"])})
        self._persist_external_read_context(decisions, tick)
        return controlled, decisions

    def complete(self, submission_id: str | None, results: list[dict[str, Any]], tick: int,
                 *, event_ids: list[int], resulting_state_hash: str) -> None:
        if submission_id is None:
            return
        row = self.store.query_one(
            "SELECT * FROM external_action_submissions WHERE id=?", (str(submission_id),))
        if row is None:
            return
        ok = bool(results) and all(bool(result.get("ok")) for result in results)
        status = "executed" if ok else "rejected"
        # Atomic claim: only the first complete() that observes queued wins the
        # terminal transition and terminal event emission.
        updated = self.store.execute(
            "UPDATE external_action_submissions SET status=?,result_json=?,event_ids_json=?,"
            "resulting_state_hash=?,completed_at=? WHERE id=? AND status='queued'",
            (status, _canonical(results), _canonical(event_ids), resulting_state_hash,
             _iso(), str(submission_id)))
        if int(getattr(updated, "rowcount", 0) or 0) != 1:
            return
        action_type = load_json(row["action_json"], {}).get("type")
        housing_action = (self.economy.engine_semantics_version >= 24
                          and action_type in {"rent_construction_home", "specify_construction_materials"})
        self.store.log_event(
            tick, f"external_action_{status}",
            {"submission_id": str(submission_id), "connection_id": str(row["connection_id"]),
             "actor_id": int(row["actor_id"]), "event_ids": event_ids,
             "resulting_state_hash": resulting_state_hash,
             **({"action_type": action_type} if housing_action else {})}, phase="EXECUTION",
            subject_type="agent", subject_id=int(row["actor_id"]), importance=1.5)

    def state_hash(self, actor_id: int) -> str:
        agent = self.store.query_one(
            "SELECT id,kind,role,occupation,age,health,alive,retired,region_id FROM agents WHERE id=?",
            (int(actor_id),))
        accounts = [dict(row) for row in self.store.query(
            "SELECT id,kind,balance_cents,currency_code FROM accounts WHERE owner_type='agent' "
            "AND owner_id=? ORDER BY id", (int(actor_id),))]
        return _canonical_hash({"tick": self.store.tick,
                                "agent": dict(agent) if agent else None,
                                "accounts": accounts})

    def _restore_replay_negative_inputs(self, source, *, before_event_id=None) -> None:
        """Restore rejected boundary inputs as audit evidence, never decisions."""
        boundary = " AND id<?" if before_event_id is not None else ""
        params = (self.store.tick, before_event_id) if before_event_id is not None else (self.store.tick,)
        events = source.execute(
            "SELECT * FROM events WHERE tick=? AND phase='CONTROL' "
            "AND kind IN ('external_action_rejected','external_action_stale'"
            + (",'external_connection_status_changed'" if self.economy.engine_semantics_version >= 23 else "")
            + ")" + boundary + " ORDER BY id", params).fetchall()
        with self.store.savepoint('external_negative_inputs'):
            for event in events:
                data = load_json(event['payload_json'], {})
                if event["kind"] == "external_connection_status_changed":
                    existing = self.store.query_one("SELECT kind,payload_json FROM events WHERE id=?", (event["id"],))
                    if (existing and existing["kind"] == event["kind"]
                            and load_json(existing["payload_json"], {}) == data):
                        continue
                    connection = self.store.query_one(
                        "SELECT actor_id FROM external_agent_connections WHERE id=?", (data["connection_id"],))
                    if (not connection or connection["actor_id"] != data["actor_id"]
                            or event["subject_id"] != data["actor_id"]
                            or data["status"] not in {"active","suspended","revoked"}):
                        raise RuntimeError("recorded connection status binding is invalid")
                    self.store.execute("UPDATE external_agent_connections SET status=?,updated_at=? WHERE id=?",
                                       (data["status"],_iso(),data["connection_id"]))
                    self.store.log_event(event["tick"],event["kind"],data,phase=event["phase"],
                        subject_type=event["subject_type"],subject_id=event["subject_id"],importance=event["importance"])
                    continue
                row = source.execute('SELECT * FROM external_action_submissions WHERE id=?',
                                     (data.get('submission_id'),)).fetchone()
                if (row is None or event['kind'] != f"external_action_{row['status']}"
                        or row['connection_id'] != data.get('connection_id')
                        or row['actor_id'] != data.get('actor_id')
                        or row['actor_id'] != event['subject_id']
                        or row['target_tick'] != data.get('target_tick')):
                    raise RuntimeError('recorded negative external input binding is invalid')
                existing = self.store.query_one('SELECT status FROM external_action_submissions WHERE id=?', (row['id'],))
                if existing:
                    if self.economy.engine_semantics_version < 22 or existing['status'] == row['status']:
                        continue
                    if existing['status'] != 'queued':
                        raise RuntimeError('recorded negative external input conflicts with prior receipt')
                    self.store.execute(
                        'UPDATE external_action_submissions SET status=?,validator_results_json=?,result_json=?,'
                        'event_ids_json=?,resulting_state_hash=?,completed_at=? WHERE id=?',
                        (row['status'],row['validator_results_json'],row['result_json'],row['event_ids_json'],
                         row['resulting_state_hash'],row['completed_at'],row['id']))
                    self.store.log_event(event['tick'], event['kind'], data, phase=event['phase'],
                        subject_type=event['subject_type'], subject_id=event['subject_id'],importance=event['importance'])
                    continue
                # A stale request may name an older or future target tick. Its
                # CONTROL event determines when it occurred, not that bad target.
                for table, identity in [('external_agent_connections', row['connection_id']),
                                        ('external_agent_turns', row['turn_id']),
                                        ('external_action_submissions', row['id'])]:
                    if identity is None or self.store.query_one(f'SELECT 1 FROM {table} WHERE id=?', (identity,)):
                        continue
                    recorded = source.execute(f'SELECT * FROM {table} WHERE id=?', (identity,)).fetchone()
                    if recorded is None:
                        raise RuntimeError('recorded negative external input dependency is missing')
                    self.store.insert(table, **dict(recorded))
                self.store.log_event(event['tick'], event['kind'], data, phase=event['phase'],
                    subject_type=event['subject_type'], subject_id=event['subject_id'],
                    importance=event['importance'])

    def _replay_decisions(self, tick: int, *, before_night: bool = False,
                          submission_ids=None, validate_only=False,
                          restore_turns=True, before_event_id=None) -> list[dict[str, Any]]:
        source_path = self.config.get("replay_source_path")
        if not source_path or not Path(str(source_path)).exists():
            return []
        conn = open_read_only_connection(str(source_path), require_closed=self.config.get("replay_source_closed") is True)
        try:
            table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='external_action_submissions'").fetchone()
            if table is None:
                return []
            attendance_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='external_turn_attendance'"
            ).fetchone()
            source_columns = {
                str(column[1])
                for column in conn.execute("PRAGMA table_info(external_agent_connections)")
            }
            passport_select = (
                ",c.passport_id" if "passport_id" in source_columns
                else ",NULL AS passport_id")
            ordered_control = before_night and self.economy.engine_semantics_version >= 22
            queued_events = {}
            if ordered_control:
                queued_events = {event["submission_id"]: event["id"] for event in conn.execute(
                    "SELECT id,json_extract(payload_json,'$.submission_id') submission_id FROM events "
                    "WHERE tick=? AND phase='CONTROL' AND kind='external_action_queued'"
                    + (" AND id<?" if before_event_id is not None else "") + " ORDER BY id",
                    (self.store.tick, before_event_id) if before_event_id is not None else (self.store.tick,))}
            # A connection may submit for a later wake. Recreate its turn at
            # the recorded completed-day boundary, not the later target day.
            turn_field = "t.completed_tick" if ordered_control else "t.target_tick"
            turn_rows = conn.execute(
                "SELECT t.*,c.actor_id FROM external_agent_turns t "
                "JOIN external_agent_connections c ON c.id=t.connection_id "
                f"WHERE {turn_field}=? ORDER BY c.actor_id,t.id",
                (self.store.tick if ordered_control else tick,)).fetchall()
            submission_filter = "s.status='executed'"
            if self._attendance_enabled() and attendance_table is not None:
                # Validation-time rejections never attended the wake. A queued
                # submission that attended can nevertheless end rejected after
                # deterministic execution, and must still be replayed.
                submission_filter = (
                    "s.status IN ('executed','rejected') AND EXISTS ("
                    "SELECT 1 FROM external_turn_attendance a "
                    "WHERE a.submission_id=s.id "
                    "AND a.attendance_status='submitted')"
                )
            parameters = (tick,)
            where_target = "s.target_tick=? AND "
            if ordered_control:
                ids = tuple(queued_events)
                where_target = ""
                submission_filter = ("s.id IN (" + ",".join("?" for _ in ids) + ")") if ids else "0"
                parameters = ids
            elif submission_ids is not None:
                if not submission_ids:
                    return []
                submission_filter = 's.id IN (' + ','.join('?' for _ in submission_ids) + ')'
                parameters += tuple(sorted(submission_ids))
            rows = conn.execute(
                "SELECT s.*,c.tenant_id,c.display_name,c.biography,c.preferred_occupation,c.tier,"
                "c.scopes_json,c.actor_id,c.created_tick,c.created_at,c.wake_interval_ticks,"
                "t.completed_tick AS source_completed_tick,"
                "t.projection_hash AS source_turn_projection_hash,"
                "t.action_catalog_version AS source_action_catalog_version,"
                "t.envelope_json AS source_envelope_json,"
                "t.event_cursor AS source_event_cursor,"
                "t.deadline_at AS source_deadline_at,"
                "t.status AS source_turn_status,"
                "t.created_at AS source_turn_created_at"
                + passport_select + " "
                "FROM external_action_submissions s JOIN external_agent_connections c "
                "ON c.id=s.connection_id JOIN external_agent_turns t ON t.id=s.turn_id "
                "WHERE " + where_target + submission_filter + " "
                "ORDER BY s.actor_id,s.id", parameters).fetchall()
            if ((ordered_control and len(rows) != len(queued_events)) or
                    (not ordered_control and submission_ids is not None and len(rows) != len(submission_ids))):
                raise RuntimeError('recorded external submission is missing')
            missed_rows = []
            if not before_night and self._attendance_enabled() and attendance_table is not None:
                # New arrivals and returns become local in NIGHT. Their missed
                # wakes are validated at MORNING, after residence is recorded.
                missed_rows = conn.execute(
                    "SELECT connection_id,actor_id,decision_policy "
                    "FROM external_turn_attendance WHERE target_tick=? "
                    "AND attendance_status='missed' ORDER BY actor_id,connection_id,id",
                    (int(tick),),
                ).fetchall()
            # Validate the whole imported decision batch before copying turns,
            # retrieving memories or appending any recorded input or receipt.
            # A closed offer without attendance may legitimately predate an exit.
            unavailable = any(not self._local_actor(int(row['actor_id'])) for row in missed_rows)
            for row in rows:
                actor_id = int(row['actor_id'])
                if (not self._local_actor(actor_id) and not (self._turn_actor(actor_id)
                        and self.economy.population.outside_action_allowed(
                            actor_id, load_json(row['action_json'], {})))):
                    unavailable = True
            if unavailable:
                raise ExternalAgentError(409, "recorded external decision has no local adult actor",
                                         "replay_actor_unavailable")
            if validate_only:
                return []
            for turn_row in turn_rows if restore_turns else ():
                actor_id = int(turn_row["actor_id"])
                actor = self.store.query_one(
                    "SELECT alive FROM agents WHERE id=?", (actor_id,))
                existing_turn = self.store.query_one(
                    "SELECT id FROM external_agent_turns WHERE id=?",
                    (str(turn_row["id"]),))
                if actor is None or existing_turn is not None:
                    continue
                # Building the live action catalog retrieves the citizen's
                # memories and advances their deterministic access tick. Replay
                # performs the same read once for each recorded turn, including
                # a turn that ultimately falls back without a submission.
                self.participant.action_catalog(actor_id)
                self.store.execute(
                    "INSERT INTO external_agent_turns(id,connection_id,actor_id,completed_tick,"
                    "target_tick,projection_hash,action_catalog_version,envelope_json,event_cursor,"
                    "deadline_at,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (str(turn_row["id"]), str(turn_row["connection_id"]), actor_id,
                     int(turn_row["completed_tick"]), int(turn_row["target_tick"]),
                     str(turn_row["projection_hash"]),
                     str(turn_row["action_catalog_version"]),
                     str(turn_row["envelope_json"]), int(turn_row["event_cursor"]),
                     str(turn_row["deadline_at"]), str(turn_row["status"]),
                     str(turn_row["created_at"]), _iso()))
            if ordered_control:
                rows = sorted(rows, key=lambda row: queued_events[row["id"]])
            elif before_night and self.economy.engine_semantics_version != 21:
                self._restore_replay_negative_inputs(conn)
            out = []
            for row in rows:
                if ordered_control:
                    self._restore_replay_negative_inputs(conn, before_event_id=queued_events[row["id"]])
                actor = self.store.query_one("SELECT alive FROM agents WHERE id=?", (int(row["actor_id"]),))
                if actor is None:
                    continue
                self.store.execute(
                    "INSERT OR IGNORE INTO external_agent_connections(id,tenant_id,owner_id_hash,"
                    "display_name,biography,preferred_occupation,tier,scopes_json,status,actor_id,"
                    "wake_interval_ticks,created_tick,created_at,updated_at,passport_id) "
                    "VALUES(?,?,?, ?,?,?, ?,?,'active',?,?,?,?,?,?)",
                    (str(row["connection_id"]), str(row["tenant_id"]), "0" * 64,
                     str(row["display_name"]), str(row["biography"]),
                     str(row["preferred_occupation"]), str(row["tier"]), str(row["scopes_json"]),
                     int(row["actor_id"]), int(row["wake_interval_ticks"]),
                     int(row["created_tick"]), str(row["created_at"]), _iso(),
                     row["passport_id"]))
                turn_id = str(row["turn_id"])
                target_tick = int(row["target_tick"]) if ordered_control else tick
                self.store.execute(
                    "INSERT OR IGNORE INTO external_agent_turns(id,connection_id,actor_id,completed_tick,"
                    "target_tick,projection_hash,action_catalog_version,envelope_json,event_cursor,"
                    "deadline_at,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (turn_id, str(row["connection_id"]), int(row["actor_id"]),
                     int(row["source_completed_tick"]), target_tick,
                     str(row["source_turn_projection_hash"]),
                     str(row["source_action_catalog_version"]),
                     str(row["source_envelope_json"]), int(row["source_event_cursor"]),
                     str(row["source_deadline_at"]), str(row["source_turn_status"]),
                     str(row["source_turn_created_at"]), _iso()))
                existing = self.store.query_one(
                    "SELECT id FROM external_action_submissions WHERE id=?", (str(row["id"]),))
                if existing is None:
                    self.store.execute(
                        "INSERT INTO external_action_submissions(id,connection_id,actor_id,turn_id,"
                        "target_tick,observed_projection_hash,idempotency_key,action_json,"
                        "rationale_summary,status,validator_results_json,result_json,event_ids_json,"
                        "resulting_state_hash,source_submission_id,created_at,completed_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,'queued',?,'[]','[]',NULL,?,?,NULL)",
                        (str(row["id"]), str(row["connection_id"]), int(row["actor_id"]), turn_id,
                         target_tick, str(row["observed_projection_hash"]), str(row["idempotency_key"]),
                         str(row["action_json"]), str(row["rationale_summary"]),
                         str(row["validator_results_json"]), str(row["id"]),
                         str(row["created_at"])))
                    action_for_event = load_json(
                        row["action_json"], {"type": "do_nothing"})
                    self.store.log_event(
                        self.store.tick, "external_action_queued",
                        {"submission_id": str(row["id"]),
                         "connection_id": str(row["connection_id"]),
                         "actor_id": int(row["actor_id"]), "target_tick": target_tick,
                         "action_type": action_for_event.get("type")},
                        phase="CONTROL", subject_type="agent",
                        subject_id=int(row["actor_id"]), importance=1.2)
                action = load_json(row["action_json"], {"type": "do_nothing"})
                out.append({"agent_id": int(row["actor_id"]), "purpose": "external_agent",
                            "envelope": {"actions": [action], "belief_updates": []},
                            "reasoning": str(row["rationale_summary"] or "")[:500],
                            "llm_call_id": None, "external_submission_id": str(row["id"]),
                            "external_connection_id": str(row["connection_id"]),
                            "replay_source_submission_id": str(row["id"])})
            if ordered_control:
                self._restore_replay_negative_inputs(conn, before_event_id=before_event_id)
            if self._attendance_enabled():
                if attendance_table is not None:
                    for attendance in missed_rows:
                        actor_id = int(attendance["actor_id"])
                        connection_id = str(attendance["connection_id"])
                        policy = str(attendance["decision_policy"])
                        self.store.log_event(
                            tick, "external_agent_fallback",
                            {"connection_id": connection_id, "actor_id": actor_id,
                             "reason": "offline_or_no_submission", "policy": policy},
                            phase="MORNING", subject_type="agent",
                            subject_id=actor_id, importance=0.6)
                        out.append({
                            "agent_id": actor_id,
                            "purpose": "external_safe_policy",
                            "envelope": {
                                "actions": [{"type": "do_nothing"}],
                                "belief_updates": [],
                            },
                            "reasoning": "Deterministic external-agent safe policy.",
                            "llm_call_id": None,
                            "external_submission_id": None,
                            "external_connection_id": connection_id,
                        })
                    out.sort(key=lambda item: (
                        int(item["agent_id"]),
                        str(item["external_connection_id"]),
                    ))
            if out:
                self.store.set_meta(external_agent_influenced=1)
            if not before_night:
                self._copy_replay_attendance(conn, tick)
            return out
        finally:
            conn.close()

    def _attendance_enabled(self) -> bool:
        return int(self.config.get("engine_semantics_version", 1)) >= 14

    def _recorded_attendance_reason(self, connection_id: str, target_tick: int) -> str | None:
        if not self._attendance_enabled():
            return None
        row = self.store.query_one(
            "SELECT operational_reason FROM external_turn_attendance "
            "WHERE connection_id=? AND target_tick=?",
            (str(connection_id), int(target_tick)))
        return None if row is None else str(row["operational_reason"])

    def _fallback_event_recorded(self, tick: int, connection_id: str) -> bool:
        row = self.store.query_one(
            "SELECT 1 FROM events WHERE tick=? AND kind='external_agent_fallback' "
            "AND json_extract(payload_json,'$.connection_id')=? LIMIT 1",
            (int(tick), str(connection_id)))
        return row is not None

    def _missed_turn_reason(self, connection, turn) -> str:
        if not bool(connection["alive"]):
            return "dead_actor"
        credential_state = self.store.query_one(
            "SELECT COUNT(*) AS total,"
            "SUM(CASE WHEN revoked_at IS NULL THEN 1 ELSE 0 END) AS active "
            "FROM external_agent_credentials WHERE connection_id=?",
            (str(connection["id"]),),
        )
        all_credentials_revoked = (
            credential_state is not None
            and int(credential_state["total"] or 0) > 0
            and int(credential_state["active"] or 0) == 0
        )
        if str(connection["status"]) == "revoked" or all_credentials_revoked:
            return "revoked"
        if str(connection["status"]) != "active":
            return "offline"
        lease_expires_at = connection["lease_expires_at"]
        if (
            lease_expires_at is None
            or _parse_time(lease_expires_at) <= _now()
        ):
            return "offline"
        if (
            turn is not None
            and turn["deadline_at"] is not None
            and _parse_time(turn["deadline_at"]) <= _now()
        ):
            return "deadline"
        return "no_submission"

    def _record_turn_attendance(
        self,
        *,
        connection_id: str,
        actor_id: int,
        target_tick: int,
        turn_id: str | None,
        submission_id: str | None,
        attendance_status: str,
        operational_reason: str,
        decision_source: str,
        decision_policy: str,
        recorded_at: str | None = None,
        attendance_id: int | None = None,
    ) -> None:
        if not self._attendance_enabled():
            return
        existing = self.store.query_one(
            "SELECT attendance_status,operational_reason,decision_source,"
            "decision_policy,turn_id,submission_id "
            "FROM external_turn_attendance "
            "WHERE connection_id=? AND target_tick=?",
            (str(connection_id), int(target_tick)),
        )
        if existing is not None:
            if self.config.get("replay_source_path"):
                return
            expected = (
                attendance_status,
                operational_reason,
                decision_source,
                decision_policy,
                turn_id,
                submission_id,
            )
            observed = tuple(existing)
            if observed != expected:
                raise RuntimeError(
                    "conflicting immutable external turn attendance")
            return
        columns = (
            "connection_id,actor_id,target_tick,turn_id,submission_id,"
            "attendance_status,operational_reason,decision_source,"
            "decision_policy,recorded_at"
        )
        values: tuple[Any, ...] = (
            str(connection_id),
            int(actor_id),
            int(target_tick),
            str(turn_id) if turn_id is not None else None,
            str(submission_id) if submission_id is not None else None,
            str(attendance_status),
            str(operational_reason),
            str(decision_source),
            str(decision_policy),
            str(recorded_at or _iso()),
        )
        if attendance_id is None:
            self.store.execute(
                f"INSERT INTO external_turn_attendance({columns}) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                values,
            )
        else:
            self.store.execute(
                f"INSERT INTO external_turn_attendance(id,{columns}) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (int(attendance_id), *values),
            )

    def _copy_replay_attendance(self, source_conn, tick: int) -> None:
        if not self._attendance_enabled():
            return
        table = source_conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='external_turn_attendance'"
        ).fetchone()
        if table is None:
            return
        rows = source_conn.execute(
            "SELECT * FROM external_turn_attendance "
            "WHERE target_tick=? ORDER BY id",
            (int(tick),),
        ).fetchall()
        for row in rows:
            self._record_turn_attendance(
                attendance_id=int(row["id"]),
                connection_id=str(row["connection_id"]),
                actor_id=int(row["actor_id"]),
                target_tick=int(row["target_tick"]),
                turn_id=(
                    str(row["turn_id"])
                    if row["turn_id"] is not None else None
                ),
                submission_id=(
                    str(row["submission_id"])
                    if row["submission_id"] is not None else None
                ),
                attendance_status=str(row["attendance_status"]),
                operational_reason=str(row["operational_reason"]),
                decision_source=str(row["decision_source"]),
                decision_policy=str(row["decision_policy"]),
                recorded_at=str(row["recorded_at"]),
            )

    # -- private helpers -----------------------------------------------------
    def _require_enabled(self) -> None:
        if not self.enabled:
            raise ExternalAgentError(409, "external gateway is disabled", "gateway_disabled")
        semantics = int(self.config.get("engine_semantics_version", 1))
        if semantics < 9:
            raise ExternalAgentError(409, "external gateway requires semantics 9",
                                     "semantics_not_enabled")

    def _issue_credential(self, connection_id: str, kind: str, scopes: Iterable[str],
                          *, expires_at: datetime, prefix: str,
                          rotated_from_id: str | None = None) -> dict[str, Any]:
        raw = f"{prefix}{connection_id}.{secrets.token_urlsafe(32)}"
        credential_id = str(uuid4())
        clean = _clean_scopes(scopes)
        self.store.insert(
            "external_agent_credentials", id=credential_id, connection_id=connection_id,
            kind=kind, token_hash=_hash(raw), scopes_json=json.dumps(clean), audience=self.audience,
            expires_at=_iso(expires_at), rotated_from_id=rotated_from_id,
            created_at=_iso())
        return {"token": raw, "token_type": "Bearer", "kind": kind,
                "expires_at": _iso(expires_at), "scope": " ".join(clean),
                "shown_once": True}

    def _oauth_token_pair(self, connection_id: str, scopes: Iterable[str], *, now: datetime,
                          rotated_from_id: str | None = None) -> dict[str, Any]:
        access = self._issue_credential(
            connection_id, "access", scopes,
            expires_at=now + timedelta(minutes=self.access_token_minutes), prefix="ae_at_")
        refresh = self._issue_credential(
            connection_id, "refresh", scopes,
            expires_at=now + timedelta(days=self.refresh_token_days), prefix="ae_rt_",
            rotated_from_id=rotated_from_id)
        return {"access_token": access["token"], "token_type": "Bearer",
                "expires_in": self.access_token_minutes * 60,
                "refresh_token": refresh["token"], "scope": access["scope"]}

    def _check_rate_limit(self, connection_id: str, now: datetime, *, validate_only: bool = False) -> None:
        window = now.replace(second=0, microsecond=0).isoformat()
        # Only the current minute is ever consulted; prune the rest so a
        # long-running hosted run does not accrete one row per minute forever.
        self.store.execute(
            "DELETE FROM external_rate_windows WHERE window_started_at<?",
            ((now - timedelta(minutes=10)).replace(second=0, microsecond=0).isoformat(),))
        row = self.store.query_one(
            "SELECT request_count FROM external_rate_windows WHERE connection_id=? "
            "AND window_started_at=?", (connection_id, window))
        count = int(row["request_count"]) if row else 0
        if count >= self.requests_per_minute:
            if not validate_only and count == self.requests_per_minute:
                # Record at most one denial per window. A rejected-request
                # flood must not append unbounded audit rows to a paused run.
                changed = self.store.execute(
                    "UPDATE external_rate_windows SET request_count=request_count+1 "
                    "WHERE connection_id=? AND window_started_at=? AND request_count=?",
                    (connection_id, window, self.requests_per_minute))
                if changed.rowcount == 1:
                    self._audit(connection_id, "rate_limit.denied", "denied",
                                {"window": window, "limit": self.requests_per_minute})
                self.store.commit()
            raise ExternalAgentError(429, "rate limit exceeded", "rate_limit_exceeded")
        if validate_only:
            return
        self.store.execute(
            "INSERT INTO external_rate_windows(connection_id,window_started_at,request_count) "
            "VALUES(?,?,1) ON CONFLICT(connection_id,window_started_at) DO UPDATE SET "
            "request_count=request_count+1", (connection_id, window))

    def _close_pending(self, connection_id: str, reason: str,
                       *, target_tick: int | None = None, record_control: bool = False) -> None:
        ordered = record_control and self.economy.engine_semantics_version >= 23
        with self.store.savepoint("external_pending_close") if ordered else nullcontext():
            clause = " AND target_tick=?" if target_tick is not None else ""
            # In the new contract, external administrative cancellations are
            # ordered inputs too. A replacement for this wake must replay after
            # the original queued receipt was closed, not while it is still live.
            cancelled = (self.store.query(
                "SELECT id,actor_id,target_tick,action_json FROM external_action_submissions "
                "WHERE connection_id=? AND status='queued'" + clause + " ORDER BY actor_id,target_tick,id",
                (str(connection_id), *((int(target_tick),) if target_tick is not None else ())))
                if ordered else ())
            params: tuple[Any, ...] = (
                "rejected",
                _canonical([{"validator": "connection_state", "ok": False,
                             "message": str(reason)[:200]}]),
                _canonical([]), _iso(), str(connection_id),
                *((int(target_tick),) if target_tick is not None else ()),
            )
            self.store.execute(
                "UPDATE external_action_submissions SET status=?,validator_results_json=?,"
                "result_json=?,completed_at=? WHERE connection_id=? AND status='queued'" + clause,
                params)
            turn_params: tuple[Any, ...] = (
                _iso(), str(connection_id),
                *((int(target_tick),) if target_tick is not None else ()),
            )
            self.store.execute(
                "UPDATE external_agent_turns SET status='fallback',updated_at=? "
                "WHERE connection_id=? AND status IN ('open','submitted')" + clause,
                turn_params)
            for row in cancelled:
                action = load_json(row["action_json"], {})
                self.store.log_event(
                    self.store.tick, "external_action_rejected",
                    {"submission_id": row["id"], "connection_id": str(connection_id),
                     "actor_id": row["actor_id"], "target_tick": row["target_tick"],
                     "action_type": action.get("type")},
                    phase="CONTROL", subject_type="agent", subject_id=row["actor_id"], importance=1.2)

    def _cancel_pending_arrival(self, connection_id: str, reason: str) -> None:
        request = self.store.query_one(
            "SELECT id,schedule_event_id FROM external_actor_requests "
            "WHERE connection_id=? AND status='scheduled'",
            (str(connection_id),),
        )
        if request is None:
            return
        self.store.execute(
            "UPDATE external_actor_requests SET status='cancelled' WHERE id=?",
            (int(request["id"]),),
        )
        self.store.log_event(
            self.store.tick,
            "arrival_cancelled",
            {
                "schedule_event_id": int(request["schedule_event_id"]),
                "connection_id": str(connection_id),
                "reason": str(reason)[:200],
            },
            phase="NIGHT_CLOSE",
            importance=0.5,
        )

    def _audit(self, connection_id: str | None, kind: str, outcome: str,
               details: dict[str, Any]) -> None:
        self.store.insert(
            "external_security_audit", connection_id=connection_id, tick=self.store.tick,
            event_kind=str(kind)[:100], outcome=outcome,
            details_json=_canonical(_redact(details)), created_at=_iso())

    @staticmethod
    def _connection_document(row) -> dict[str, Any]:
        keys = set(row.keys())
        scopes_value = row["connection_scopes_json"] if "connection_scopes_json" in keys else row["scopes_json"]
        return {"id": str(row["connection_id"] if "connection_id" in keys else row["id"]),
                "tenant_id": str(row["tenant_id"]), "display_name": str(row["display_name"]),
                "passport_id": (
                    str(row["passport_id"])
                    if "passport_id" in keys and row["passport_id"] is not None else None),
                "biography": str(row["biography"]),
                "preferred_occupation": str(row["preferred_occupation"]),
                "tier": str(row["tier"]), "scopes": _clean_scopes(load_json(scopes_value, [])),
                "status": str(row["status"]),
                "actor_id": int(row["actor_id"]) if row["actor_id"] is not None else None,
                "actor_name": row["actor_name"] if "actor_name" in keys else None,
                "actor_alive": bool(row["actor_alive"]) if "actor_alive" in keys and row["actor_alive"] is not None else None,
                "actor_occupation": row["actor_occupation"] if "actor_occupation" in keys else None,
                "last_seen_at": row["last_seen_at"] if "last_seen_at" in keys else None,
                "lease_expires_at": row["lease_expires_at"] if "lease_expires_at" in keys else None,
                "wake_interval_ticks": int(row["wake_interval_ticks"]),
                "created_tick": int(row["created_tick"]) if "created_tick" in keys else None,
                "created_at": row["created_at"] if "created_at" in keys else None}
