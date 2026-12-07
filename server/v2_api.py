"""Cursor-paginated Legal-Political Economy projections and God-mode actions."""
from __future__ import annotations

import json
import secrets
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from communications.policy import Principal
from engine.actions import ActionExecutor
from engine.store import load_json
from operator_workspace import OperatorWorkspace, WorkspaceConflict, WorkspaceNotFound
from world.narrative_director import (
    build_daily_dossier,
    build_season_broadcast,
    render_dossier_html,
)
from server.projections import (
    build_causal_projection,
    build_envelope,
    build_events,
    build_message,
    build_search,
    build_snapshot,
    build_threads,
    build_unsealing_feed,
    build_agent_journey,
    build_living_agents_workspace,
    build_construction_project_detail,
    build_construction_projects,
    construction_projects_as_of,
    build_experiments_workspace,
    build_markets_workspace,
    build_organizations_workspace,
    build_politics_law_workspace,
    build_world_flows,
    build_world_workspace,
    build_world_map_organizations,
    build_world_map_geography,
    resolve_tick,
    PROJECT_KINDS,
    PROJECT_STATUSES,
    CONSTRUCTION_KINDS,
    CONSTRUCTION_STATUSES,
    SEARCH_KINDS,
)
from server.projections.cache import ProjectionSnapshotCache
from server.projections.envelope import (
    ProjectionRequestError,
    lineage,
    ordinary_principal_for_store,
    validate_fork,
    semantics_version,
)
from server.projections.events import build_backfill
from server.projections.price_lab import build_price_lab
from server.projections.city_conversations import build_city_conversations
from server.projections.city_news import build_city_news
from server.projections.city_activity import CATEGORIES, build_city_activity
from server.projections.city_society import build_city_households, build_city_institutions
from server.projections.construction import housing_supply_as_of
from server.projections.construction import hidden_home_place_ids, redact_hidden_home_locations
from server.projections.legal_relief import monetary_relief_as_of
from server.projections.population import (
    PopulationProjectionError, population_at, population_counts, local_ids, resident_presence_at,
)


class GodActionBody(BaseModel):
    actor_id: int
    expected_tick: int
    action: dict[str, Any]
    rationale_summary: str = ""


class ForkBody(BaseModel):
    expected_tick: int


class InvestigationCreateBody(BaseModel):
    title: str = Field(min_length=1, max_length=160)
    fork_id: str | None = None
    pinned_tick: int | None = Field(default=None, ge=0)
    query: dict[str, Any] = Field(default_factory=dict)
    layout: dict[str, Any] = Field(default_factory=dict)


class InvestigationUpdateBody(BaseModel):
    expected_version: int = Field(ge=1)
    title: str | None = Field(default=None, min_length=1, max_length=160)
    pinned_tick: int | None = Field(default=None, ge=0)
    query: dict[str, Any] | None = None
    layout: dict[str, Any] | None = None


class InvestigationItemBody(BaseModel):
    item_kind: str = Field(min_length=1, max_length=80)
    stable_ref: dict[str, Any]
    note: str = Field(default="", max_length=4000)
    label: str | None = Field(default=None, max_length=160)
    color: str | None = Field(default=None, max_length=40)


class HypothesisBody(BaseModel):
    statement: str = Field(min_length=1, max_length=2000)
    status: str = "open"


def _page(rows, limit: int) -> dict[str, Any]:
    items = [dict(row) for row in rows]
    return {"items": items, "next_cursor": int(items[-1]["id"]) if len(items) == limit else None}


def install_v2_routes(app, world, controller, *, operator_workspace=None) -> None:
    router = APIRouter(prefix="/api/v2", tags=["legal-political-economy-v2"])
    store = world.store
    @app.exception_handler(PopulationProjectionError)
    async def population_history_unavailable(_request, exc):
        return JSONResponse(status_code=409, content={'detail': str(exc)})
    projection_cache = getattr(controller, "projection_cache", None)
    if projection_cache is None:
        projection_cache = ProjectionSnapshotCache()
    workspace_config = world.config.get("operator_workspace", {})
    workspace_path = Path(workspace_config.get(
        "path", Path(store.path).parent / "operator-workspace.db"))
    if operator_workspace is None:
        operator_workspace = OperatorWorkspace(workspace_path, world_path=store.path)
    else:
        workspace_path = operator_workspace.path
    app.state.operator_workspace = operator_workspace
    # Local mode has no login; rotate the CSRF secret per process/run instead
    # of publishing a shared default. Browsers still cannot attach the custom
    # header cross-origin without a successful preflight.
    csrf_token = str(
        workspace_config.get("csrf_token") or secrets.token_urlsafe(32))
    from server.city_observations_api import install_city_observation_routes
    install_city_observation_routes(app, world, controller, operator_workspace, csrf_token=csrf_token)
    from server.research_api import install_research_routes
    install_research_routes(app, world, controller, csrf_token=csrf_token, workspace_path=workspace_path)
    from server.household_finances_api import install_household_finance_routes
    install_household_finance_routes(app, world, controller, csrf_token=csrf_token)
    from server.multiverse_api import install_multiverse_routes
    install_multiverse_routes(app, world, controller, csrf_token=csrf_token)

    def projection_principal(
        *, agent_id: int | None = None, disclosure_case_id: int | None = None,
        truth: bool = False, owner_id: str = "local-operator",
        as_of_tick: int | None = None,
    ) -> tuple[Principal, Any]:
        if getattr(controller, "hosted_safe", False):
            if truth:
                raise HTTPException(
                    status_code=403,
                    detail="operator truth inspection is disabled in hosted mode",
                )
            if agent_id is not None or disclosure_case_id is not None:
                raise HTTPException(
                    status_code=403,
                    detail="agent-scoped inspection is disabled in hosted mode",
                )
        if truth:
            principal = Principal(
                f"operator:{owner_id}", operator_truth=True,
                disclosure_case_id=disclosure_case_id)
            run_lineage = lineage(store)
            audit = operator_workspace.truth_audit(
                owner_id=owner_id, run_id=run_lineage["run_id"],
                fork_id=run_lineage["fork_id"])
            return principal, audit
        if agent_id is not None:
            if not store.query_one("SELECT 1 FROM agents WHERE id=?", (int(agent_id),)):
                raise HTTPException(status_code=404, detail="view not found")
            return Principal(
                f"agent:{int(agent_id)}", agent_id=int(agent_id),
                disclosure_case_id=disclosure_case_id), None
        return ordinary_principal_for_store(
            store, getattr(world, "config", None), as_of_tick=as_of_tick
        ), None

    def projection_tick(tick: str | int | None, fork_id: str | None) -> int:
        try:
            validate_fork(store, fork_id)
            return resolve_tick(store, tick)
        except ProjectionRequestError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    def require_csrf(value: str | None) -> None:
        if not value or value != csrf_token:
            raise HTTPException(status_code=403, detail="valid CSRF token required")

    @router.get("/mode")
    async def local_mode():
        hosted = bool(controller.hosted_safe)
        citizenship = getattr(app.state, "citizenship_service", None)
        navigation = None
        if not hosted and citizenship is not None and citizenship.enabled:
            from server.citizenship_api import navigation_document
            navigation = navigation_document(citizenship)
        return {
            "mode": "hosted" if hosted else "local",
            "hosted": hosted,
            "api_base": "/api/v2",
            "navigation": navigation,
        }

    @router.get("/snapshot")
    async def world_snapshot(
        tick: str = Query("live"), fork_id: str | None = None,
        domains: str = Query("summary,alerts,communications,events"),
        agent_id: int | None = Query(default=None, gt=0),
    ):
        as_of_tick = projection_tick(tick, fork_id)
        principal, _ = projection_principal(agent_id=agent_id, as_of_tick=as_of_tick)
        selected = tuple(sorted({item.strip() for item in domains.split(",") if item.strip()}))
        data = projection_cache.snapshot(
            store, principal, as_of_tick=as_of_tick, domains=selected)
        return build_envelope(
            store, principal, "world.snapshot", data, as_of_tick=as_of_tick)

    @router.get("/events")
    async def event_projection(
        tick: str = Query("live"), fork_id: str | None = None,
        after: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500),
        filters: str = Query(""), agent_id: int | None = Query(default=None, gt=0),
    ):
        as_of_tick = projection_tick(tick, fork_id)
        principal, _ = projection_principal(agent_id=agent_id)
        kinds = tuple(sorted({item.strip() for item in filters.split(",") if item.strip()}))
        if len(kinds) > 50:
            raise HTTPException(
                status_code=422, detail="at most 50 event kind filters are accepted")
        data = build_events(
            store, as_of_tick=as_of_tick, after_id=after, limit=limit, kinds=kinds)
        return build_envelope(store, principal, "events.page", data, as_of_tick=as_of_tick)

    @router.get("/city/activity")
    async def city_activity(
        tick: str = Query("live"), fork_id: str | None = None,
        offset: int = Query(0, ge=0), limit: int = Query(40, ge=1, le=200),
        actor_id: int | None = Query(default=None, gt=0),
        category: str = Query("all"), through_id: int | None = Query(default=None, ge=0),
    ):
        as_of_tick = projection_tick(tick, fork_id)
        if category not in CATEGORIES:
            raise HTTPException(status_code=422, detail="unsupported activity category")
        data = build_city_activity(store, as_of_tick=as_of_tick, offset=offset,
                                   limit=limit, actor_id=actor_id, category=category,
                                   through_id=through_id)
        principal, _ = projection_principal()
        return build_envelope(store, principal, "city.activity", data,
                              as_of_tick=as_of_tick)

    @router.get("/city/news")
    async def city_news(
        tick: str = Query("live"), fork_id: str | None = None,
        limit: int = Query(30, ge=1, le=100), before_id: int | None = Query(None, ge=1),
    ):
        as_of_tick = projection_tick(tick, fork_id)
        principal, _ = projection_principal()
        data = build_city_news(store, as_of_tick=as_of_tick, limit=limit, before_id=before_id)
        return build_envelope(store, principal, "city.news", data, as_of_tick=as_of_tick)

    @router.get("/search")
    async def search_projection(
        q: str = Query(),
        tick: str = Query("live"), fork_id: str | None = None,
        kinds: str = Query(",".join(SEARCH_KINDS)),
        limit: int = Query(8, ge=1, le=20),
    ):
        query = q.strip()
        if not 2 <= len(query) <= 100:
            raise HTTPException(status_code=422, detail="search query must contain 2-100 characters")
        requested = tuple(item.strip() for item in kinds.split(",") if item.strip())
        requested = requested or SEARCH_KINDS
        unknown = sorted(set(requested) - set(SEARCH_KINDS))
        if unknown:
            raise HTTPException(status_code=422, detail="unsupported search kind")
        selected = tuple(kind for kind in SEARCH_KINDS if kind in set(requested))
        as_of_tick = projection_tick(tick, fork_id)
        principal, _ = projection_principal(as_of_tick=as_of_tick)
        data = build_search(
            store,
            principal,
            query=query,
            as_of_tick=as_of_tick,
            kinds=selected,
            limit=limit,
        )
        return build_envelope(
            store, principal, "search.results", data, as_of_tick=as_of_tick)

    @router.get("/communications/summary")
    async def communication_summary(
        tick: str = Query("live"), fork_id: str | None = None,
    ):
        as_of_tick = projection_tick(tick, fork_id)
        principal, _ = projection_principal(as_of_tick=as_of_tick)
        data = projection_cache.snapshot(
            store, principal, as_of_tick=as_of_tick, domains=("communications",))[
                "communications"]
        return build_envelope(
            store, principal, "communications.summary", data, as_of_tick=as_of_tick)

    from collections import OrderedDict
    from copy import deepcopy
    from threading import RLock

    unsealing_cache: OrderedDict[tuple, dict] = OrderedDict()
    unsealing_cache_lock = RLock()

    @router.get("/communications/unsealing")
    async def communication_unsealing(
        tick: str = Query("live"), fork_id: str | None = None,
        limit: int = Query(50, ge=1, le=100),
        before_id: int | None = Query(default=None, ge=1),
        truth: bool = False,
        agent_id: int | None = Query(default=None, gt=0),
        disclosure_case_id: int | None = Query(default=None, gt=0),
    ):
        if truth or agent_id is not None or disclosure_case_id is not None:
            raise HTTPException(
                status_code=403,
                detail="unsealing feed only serves lag-authorized public disclosures",
            )
        as_of_tick = projection_tick(tick, fork_id)
        principal, _ = projection_principal(as_of_tick=as_of_tick)
        run_lineage = lineage(store)
        cache_key = (
            run_lineage["run_id"],
            run_lineage["fork_id"],
            int(as_of_tick),
            int(limit),
            before_id,
            principal.unseal_lag_ticks,
            int(store.conn.total_changes),
        )
        with unsealing_cache_lock:
            cached = unsealing_cache.get(cache_key)
            if cached is not None:
                unsealing_cache.move_to_end(cache_key)
                return deepcopy(cached)
        data = build_unsealing_feed(
            store, principal, as_of_tick=as_of_tick, limit=limit, before_id=before_id)
        envelope = build_envelope(
            store, principal, "communications.unsealing", data, as_of_tick=as_of_tick)
        if int(store.conn.total_changes) == cache_key[-1]:
            with unsealing_cache_lock:
                unsealing_cache[cache_key] = deepcopy(envelope)
                unsealing_cache.move_to_end(cache_key)
                while len(unsealing_cache) > 32:
                    unsealing_cache.popitem(last=False)
        return envelope

    season_cache: OrderedDict[tuple, dict] = OrderedDict()
    season_cache_lock = RLock()

    @router.get("/season/broadcast")
    async def season_broadcast(
        tick: str = Query("live"),
        fork_id: str | None = None,
        story_limit: int = Query(12, ge=1, le=50),
        leaderboard_limit: int = Query(50, ge=1, le=100),
        truth: bool = False,
        agent_id: int | None = Query(default=None, gt=0),
        disclosure_case_id: int | None = Query(default=None, gt=0),
    ):
        if truth or agent_id is not None or disclosure_case_id is not None:
            raise HTTPException(
                status_code=403,
                detail="season broadcast only serves lag-authorized public observer data",
            )
        as_of_tick = projection_tick(tick, fork_id)
        principal, _ = projection_principal(as_of_tick=as_of_tick)
        run_lineage = lineage(store)
        cache_key = (
            "broadcast",
            run_lineage["run_id"],
            run_lineage["fork_id"],
            int(as_of_tick),
            int(story_limit),
            int(leaderboard_limit),
            principal.unseal_lag_ticks,
            int(store.conn.total_changes),
        )
        with season_cache_lock:
            cached = season_cache.get(cache_key)
            if cached is not None:
                season_cache.move_to_end(cache_key)
                return deepcopy(cached)
        data = build_season_broadcast(
            store,
            as_of_tick=as_of_tick,
            unseal_lag_ticks=principal.unseal_lag_ticks,
            story_limit=story_limit,
            leaderboard_limit=leaderboard_limit,
        )
        envelope = build_envelope(
            store, principal, "season.broadcast", data, as_of_tick=as_of_tick
        )
        if int(store.conn.total_changes) == cache_key[-1]:
            with season_cache_lock:
                season_cache[cache_key] = deepcopy(envelope)
                season_cache.move_to_end(cache_key)
                while len(season_cache) > 32:
                    season_cache.popitem(last=False)
        return envelope

    @router.get("/season/dossier")
    async def season_dossier(
        tick: str = Query("live"),
        fork_id: str | None = None,
        limit: int = Query(12, ge=1, le=50),
        format: Literal["json", "html"] = Query("json"),
        truth: bool = False,
        agent_id: int | None = Query(default=None, gt=0),
        disclosure_case_id: int | None = Query(default=None, gt=0),
    ):
        if truth or agent_id is not None or disclosure_case_id is not None:
            raise HTTPException(
                status_code=403,
                detail="daily unsealing dossier only serves lag-authorized public disclosures",
            )
        as_of_tick = projection_tick(tick, fork_id)
        principal, _ = projection_principal(as_of_tick=as_of_tick)
        data = build_daily_dossier(
            store,
            as_of_tick=as_of_tick,
            unseal_lag_ticks=principal.unseal_lag_ticks,
            limit=limit,
        )
        if format == "html":
            return HTMLResponse(content=render_dossier_html(data))
        return build_envelope(
            store, principal, "season.dossier", data, as_of_tick=as_of_tick
        )

    @router.get("/communications/threads")
    async def communication_threads(
        tick: str = Query("live"), fork_id: str | None = None,
        agent_id: int | None = Query(default=None, gt=0),
        disclosure_case_id: int | None = Query(default=None, gt=0),
        truth: bool = False, after: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=200),
        x_operator_id: str = Header("local-operator"),
    ):
        as_of_tick = projection_tick(tick, fork_id)
        principal, audit = projection_principal(
            agent_id=agent_id, disclosure_case_id=disclosure_case_id,
            truth=truth, owner_id=x_operator_id, as_of_tick=as_of_tick)
        data = build_threads(
            store, principal, as_of_tick=as_of_tick,
            after_thread_id=after, limit=limit, truth_audit=audit)
        return build_envelope(
            store, principal, "communications.threads", data, as_of_tick=as_of_tick)

    @router.get("/communications/messages/{message_id}")
    async def communication_message(
        message_id: int, tick: str = Query("live"), fork_id: str | None = None,
        agent_id: int | None = Query(default=None, gt=0),
        disclosure_case_id: int | None = Query(default=None, gt=0),
        truth: bool = False, x_operator_id: str = Header("local-operator"),
    ):
        as_of_tick = projection_tick(tick, fork_id)
        principal, audit = projection_principal(
            agent_id=agent_id, disclosure_case_id=disclosure_case_id,
            truth=truth, owner_id=x_operator_id, as_of_tick=as_of_tick)
        data = build_message(
            store, principal, int(message_id), as_of_tick=as_of_tick,
            include_body=True, truth_audit=audit)
        if data is None:
            raise HTTPException(status_code=404, detail="message not found")
        return build_envelope(
            store, principal, "communications.message", data, as_of_tick=as_of_tick)

    @router.get("/causal/{kind}/{object_id}")
    async def causal_projection_v1(
        kind: str, object_id: int, tick: str = Query("live"),
        fork_id: str | None = None, depth: int = Query(3, ge=0, le=6),
        relations: str = Query(""), authority: str = Query(""),
        agent_id: int | None = Query(default=None, gt=0), truth: bool = False,
        x_operator_id: str = Header("local-operator"),
    ):
        as_of_tick = projection_tick(tick, fork_id)
        principal, audit = projection_principal(
            agent_id=agent_id, truth=truth, owner_id=x_operator_id, as_of_tick=as_of_tick)
        try:
            data = build_causal_projection(
                store, principal, kind, object_id, as_of_tick=as_of_tick, depth=depth,
                relations=tuple(sorted({item for item in relations.split(",") if item})),
                authorities=tuple(sorted({item for item in authority.split(",") if item})),
                truth_audit=audit)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="causal reference not found") from exc
        if data["root"] is None:
            raise HTTPException(status_code=404, detail="causal reference not found")
        return build_envelope(
            store, principal, "causal.neighborhood", data, as_of_tick=as_of_tick)

    @router.get("/backfill")
    async def projection_backfill(
        after: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500),
        fork_id: str | None = None, agent_id: int | None = Query(default=None, gt=0),
    ):
        as_of_tick = projection_tick("live", fork_id)
        principal, _ = projection_principal(agent_id=agent_id)
        data = build_backfill(store, after_cursor=after, limit=limit, as_of_tick=as_of_tick)
        return build_envelope(
            store, principal, "projection.backfill", data, as_of_tick=as_of_tick)

    @router.get("/entities/{kind}/{object_id}")
    async def entity_projection(
        kind: str, object_id: int, tick: str = Query("live"),
        fork_id: str | None = None,
    ):
        as_of_tick = projection_tick(tick, fork_id)
        principal, _ = projection_principal()
        if kind == "place":
            data = world.economy.city.place_detail(object_id, as_of_tick)
            if data is None:
                raise HTTPException(status_code=404, detail="entity not found")
            return build_envelope(
                store, principal, "entity.detail",
                {"kind": kind, **data},
                as_of_tick=as_of_tick,
            )
        if kind == "agency":
            data = world.economy.city.agency_detail(object_id, as_of_tick)
            if data is None:
                raise HTTPException(status_code=404, detail="entity not found")
            return build_envelope(
                store, principal, "entity.detail",
                {"kind": kind, **data},
                as_of_tick=as_of_tick,
            )
        table_and_fields = {
            "agent": ("agents", "id,name,role,occupation,population_tier,region_id,alive"),
            "firm": ("firms", "id,name,sector,status,region_id,inventory"),
            "bank": ("banks", "id,name,status,reserve_requirement_bps"),
        }
        definition = table_and_fields.get(kind)
        if definition is None:
            raise HTTPException(status_code=404, detail="entity not found")
        sql = f"SELECT {definition[1]} FROM {definition[0]} WHERE id=?"
        with store.transaction_lock():
            if tick == "live":
                as_of_tick = store.committed_tick
            if as_of_tick == store.committed_tick and store.conn.in_transaction:
                # A separate WAL reader sees the actual committed tables,
                # including when the final day marker has advanced but the
                # outer batch has not released yet.
                if store.path == ":memory:":
                    raise HTTPException(status_code=409, detail="entity detail available after the day commits")
                from contextlib import closing
                from engine.store import open_read_only_connection
                with closing(open_read_only_connection(store.path)) as reader:
                    reader.execute("BEGIN")
                    if reader.execute("SELECT active_tick FROM run_meta WHERE id=1").fetchone()[0] is not None:
                        raise HTTPException(status_code=409, detail="entity detail available after the day commits")
                    row = reader.execute(sql, (int(object_id),)).fetchone()
            elif store.active_tick is not None:
                raise HTTPException(status_code=409, detail="entity detail available after the day commits")
            elif as_of_tick != store.tick:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"historical entity detail for '{kind}' at tick {as_of_tick} is "
                        f"unavailable from mutable live tables (current tick is {store.tick})"
                    ),
                )
            else:
                row = store.query_one(sql, (int(object_id),))
        if row is None:
            raise HTTPException(status_code=404, detail="entity not found")
        return build_envelope(
            store, principal, "entity.detail", {"kind": kind, **dict(row)},
            as_of_tick=as_of_tick)

    @router.get("/world-map")
    async def world_map_projection(
        tick: str = Query("live"), fork_id: str | None = None,
        layers: str = Query(
            "regions,agents,organizations,banks,places,presence,construction_projects"),
        population: Literal["core", "all", "clusters"] = Query("core"),
    ):
        as_of_tick = projection_tick(tick, fork_id)
        principal, _ = projection_principal()
        selected = {item.strip() for item in layers.split(",") if item.strip()}
        data: dict[str, Any] = {}
        visible_construction = construction_projects_as_of(store, as_of_tick=as_of_tick)
        hidden_homes = hidden_home_place_ids(store, as_of_tick, visible_construction)
        geography = (build_world_map_geography(store, as_of_tick=as_of_tick)
                     if selected.intersection({"regions", "agents"}) else None)
        cohort = geography.get('population') if geography is not None else population_at(store, as_of_tick)
        residents = local_ids(cohort) if cohort is not None else None
        if "regions" in selected:
            data["regions"] = geography["regions"]
        if "agents" in selected:
            population_row = store.query_one(
                "SELECT COUNT(*) AS total,"
                "SUM(CASE WHEN population_tier='core' OR COALESCE(pinned_core,0)=1 "
                "THEN 1 ELSE 0 END) AS core "
                "FROM agents WHERE arrived_tick<=? "
                "AND (died_tick IS NULL OR died_tick>?)",
                (as_of_tick, as_of_tick),
            )
            total_population = int(population_row["total"] or 0)
            core_population = int(population_row["core"] or 0)
            if residents is not None:
                total_population = len(residents)
                core_population = sum(row['id'] in residents for row in store.query(
                    "SELECT id FROM agents WHERE population_tier='core' OR COALESCE(pinned_core,0)=1"))
            live_active_ids = sorted({
                int(item["agent_id"])
                for item in world.gateway.active_agent_status()
            }) if tick == "live" else []
            if residents is not None:
                live_active_ids = [aid for aid in live_active_ids if aid in residents]
            agent_scope_params: tuple[int, ...] = ()
            agent_scope = ""
            if population in {"core", "clusters"}:
                active_clause = ""
                if live_active_ids:
                    placeholders = ",".join("?" for _ in live_active_ids)
                    active_clause = f" OR a.id IN ({placeholders})"
                    agent_scope_params = tuple(live_active_ids)
                agent_scope = (
                    "AND (a.population_tier='core' OR COALESCE(a.pinned_core,0)=1"
                    f"{active_clause}) "
                )
            data["agents"] = [dict(row) for row in store.query(
                "SELECT a.id,a.name,a.role,a.occupation,a.region_id,"
                "a.population_tier,ep.slot,"
                "CASE WHEN (COALESCE(a.population_tier,'periphery')<>'core' "
                "AND COALESCE(a.pinned_core,0)<>1) "
                "OR p.kind='licensing_office' THEN NULL ELSE ep.place_id END "
                "AS place_id,"
                "CASE WHEN (COALESCE(a.population_tier,'periphery')<>'core' "
                "AND COALESCE(a.pinned_core,0)<>1) "
                "OR p.kind='licensing_office' THEN NULL ELSE p.name END "
                "AS place_name,"
                "CASE WHEN (COALESCE(a.population_tier,'periphery')<>'core' "
                "AND COALESCE(a.pinned_core,0)<>1) "
                "THEN NULL WHEN p.kind='licensing_office' THEN r.x "
                "ELSE COALESCE(p.x,r.x) END AS x,"
                "CASE WHEN (COALESCE(a.population_tier,'periphery')<>'core' "
                "AND COALESCE(a.pinned_core,0)<>1) "
                "THEN NULL WHEN p.kind='licensing_office' THEN r.y "
                "ELSE COALESCE(p.y,r.y) END AS y "
                "FROM agents a LEFT JOIN regions r ON r.id=a.region_id "
                "LEFT JOIN effective_presence ep ON ep.agent_id=a.id "
                "AND ep.tick=? AND ep.slot='business' "
                "LEFT JOIN places p ON p.id=ep.place_id "
                "WHERE a.arrived_tick<=? "
                "AND (a.died_tick IS NULL OR a.died_tick>?) "
                f"{agent_scope}ORDER BY a.id",
                (as_of_tick, as_of_tick, as_of_tick, *agent_scope_params))]
            if residents is not None:
                data['agents'] = [{**agent, 'modeled_residence': cohort[agent['id']]}
                                  for agent in data['agents'] if agent['id'] in residents]
            region_by_id = {row["id"]: row for row in geography["regions"]}
            for agent in data["agents"]:
                agent["region_id"] = geography["agent_regions"].get(int(agent["id"]))
                if agent["place_id"] is None and agent["x"] is not None:
                    region = region_by_id.get(agent["region_id"], {})
                    agent["x"], agent["y"] = region.get("x"), region.get("y")
            redact_hidden_home_locations(store, data["agents"], hidden_homes)
            clusters = []
            if population == "clusters":
                cluster_exclusion = ""
                cluster_params: tuple[int, ...] = ()
                if live_active_ids:
                    placeholders = ",".join("?" for _ in live_active_ids)
                    cluster_exclusion = f"AND a.id NOT IN ({placeholders}) "
                    cluster_params = tuple(live_active_ids)
                regional_clusters: dict[int | None, int] = {}
                for row in store.query(
                    "SELECT a.id FROM agents a "
                    "WHERE a.arrived_tick<=? "
                    "AND (a.died_tick IS NULL OR a.died_tick>?) "
                    "AND NOT (COALESCE(a.population_tier,'periphery')='core' "
                    "OR COALESCE(a.pinned_core,0)=1) "
                    f"{cluster_exclusion}ORDER BY a.id",
                    (as_of_tick, as_of_tick, *cluster_params),
                ):
                    if residents is not None and row['id'] not in residents:
                        continue
                    region_id = geography["agent_regions"].get(int(row["id"]))
                    regional_clusters[region_id] = regional_clusters.get(region_id, 0) + 1
                for region_id in sorted(regional_clusters, key=lambda value: -1 if value is None else value):
                    region = region_by_id.get(region_id, {})
                    clusters.append({
                        "id": f"region-{region_id if region_id is not None else 'unassigned'}-periphery",
                        "region_id": int(region_id) if region_id is not None else None,
                        "label": str(region.get("name") or "Unassigned residents"),
                        "count": regional_clusters[region_id],
                        "x": region.get("x"),
                        "y": region.get("y"),
                    })
                data["population_clusters"] = clusters
            data["population_mode"] = population
            data["population_summary"] = {
                **population_counts(cohort),
                "total": total_population,
                "core": core_population,
                "periphery": max(0, total_population - core_population),
                "rendered_agents": len(data["agents"]),
                "clustered_agents": sum(item["count"] for item in clusters),
            }
        if "organizations" in selected:
            data["organizations"] = build_world_map_organizations(
                store, as_of_tick=as_of_tick)
        if "households" in selected:
            data["households"] = build_city_households(store, as_of_tick=as_of_tick)
        if "institutions" in selected:
            data["institutions"] = build_city_institutions(store, as_of_tick=as_of_tick)
        if "banks" in selected:
            # Public institution identity only. Banks have no recorded place,
            # so the city must label their positions as derived display slots.
            data["banks"] = [dict(row) for row in store.query(
                "SELECT id,name,region_id,CASE WHEN failed_tick IS NOT NULL "
                "AND failed_tick<=? THEN 'failed' ELSE 'open' END AS status "
                "FROM banks ORDER BY id", (as_of_tick,))]

        if "places" in selected:
            data["places"] = [place for place in world.economy.city.map_places(as_of_tick)
                              if place["id"] not in hidden_homes]
        if "construction_projects" in selected:
            data["construction_projects"] = visible_construction
            housing_supply = housing_supply_as_of(store, as_of_tick)
            if housing_supply is not None:
                data["housing_supply"] = housing_supply
        if "presence" in selected:
            # Presence can carry exact place coordinates. Keep peripheral
            # identities out of every observer mode so `all` can lay them out
            # safely and `clusters` cannot be reversed through a sibling layer.
            core_agent_ids = {
                int(row["id"]) for row in store.query(
                    "SELECT id FROM agents WHERE arrived_tick<=? "
                    "AND (died_tick IS NULL OR died_tick>?) "
                    "AND (population_tier='core' OR COALESCE(pinned_core,0)=1)",
                    (as_of_tick, as_of_tick),
                )
            }
            presence_rows = (resident_presence_at(store, as_of_tick, cohort) if cohort is not None
                             else world.economy.city.map_presence(as_of_tick, public=True))
            data["presence"] = [
                item for item in presence_rows
                if item.get("place_id") not in hidden_homes
                and (item.get("agent_id") is None
                     or int(item["agent_id"]) in core_agent_ids)
            ]
        if "flows" in selected:
            data["flows"] = build_world_flows(store, as_of_tick=as_of_tick)
        return build_envelope(
            store, principal, "world.map", data, as_of_tick=as_of_tick)

    def workspace_envelope(slug: str, data: dict[str, Any], as_of_tick: int):
        principal, _ = projection_principal()
        return build_envelope(
            store, principal, f"workspace.{slug}", data,
            as_of_tick=as_of_tick)

    @router.get("/workspaces/world")
    async def world_workspace(tick: str = Query("live"), fork_id: str | None = None):
        as_of_tick = projection_tick(tick, fork_id)
        return workspace_envelope(
            "world", build_world_workspace(store, as_of_tick=as_of_tick), as_of_tick)

    def living_runtime(tick: str) -> list[dict[str, Any]]:
        if tick != "live":
            return []
        gateway = getattr(world, "gateway", None)
        if gateway is None or not hasattr(gateway, "active_agent_status"):
            return []
        return list(gateway.active_agent_status())

    @router.get("/workspaces/living-agents")
    async def living_agents_workspace(
        tick: str = Query("live"), fork_id: str | None = None,
        agent_id: int | None = Query(default=None, gt=0),
        project_kind: str = Query("all"), status: str = Query("all"),
        after: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=200),
    ):
        if project_kind != "all" and project_kind not in PROJECT_KINDS:
            raise HTTPException(
                status_code=422, detail="unknown Living Agents project kind"
            )
        if status != "all" and status not in PROJECT_STATUSES:
            raise HTTPException(
                status_code=422, detail="unknown Living Agents project status"
            )
        as_of_tick = projection_tick(tick, fork_id)
        data = build_living_agents_workspace(
            store, as_of_tick=as_of_tick, agent_id=agent_id,
            project_kind=project_kind, status=status, after=after, limit=limit,
            runtime=living_runtime(tick),
        )
        return workspace_envelope("living_agents", data, as_of_tick)

    @router.get("/agents/{agent_id}/journey")
    async def agent_journey(
        agent_id: int, tick: str = Query("live"),
        fork_id: str | None = None, after: int = Query(0, ge=0),
        limit: int = Query(100, ge=1, le=200),
    ):
        as_of_tick = projection_tick(tick, fork_id)
        runtime = next(
            (
                item for item in living_runtime(tick)
                if int(item.get("agent_id", -1)) == int(agent_id)
            ),
            None,
        )
        data = build_agent_journey(
            store, agent_id=agent_id, as_of_tick=as_of_tick,
            after=after, limit=limit, runtime=runtime,
        )
        if data is None:
            raise HTTPException(
                status_code=404, detail="agent not found at the selected tick"
            )
        return workspace_envelope("agent_journey", data, as_of_tick)

    @router.get("/construction-projects")
    async def construction_projects(
        tick: str = Query("live"), fork_id: str | None = None,
        project_kind: str = Query("all"), status: str = Query("all"),
        after: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=200),
    ):
        if project_kind != "all" and project_kind not in CONSTRUCTION_KINDS:
            raise HTTPException(
                status_code=422, detail="unknown construction project kind")
        if status != "all" and status not in CONSTRUCTION_STATUSES:
            raise HTTPException(
                status_code=422, detail="unknown construction project status")
        as_of_tick = projection_tick(tick, fork_id)
        data = build_construction_projects(
            store, as_of_tick=as_of_tick, project_kind=project_kind,
            status=status, after=after, limit=limit)
        return workspace_envelope("construction_projects", data, as_of_tick)

    @router.get("/construction-projects/{project_id}")
    async def construction_project_detail(
        project_id: str, tick: str = Query("live"),
        fork_id: str | None = None,
    ):
        as_of_tick = projection_tick(tick, fork_id)
        data = build_construction_project_detail(
            store, project_id=project_id, as_of_tick=as_of_tick)
        if data is None:
            raise HTTPException(
                status_code=404,
                detail="construction project not found at the selected tick")
        return workspace_envelope(
            "construction_project_detail", data, as_of_tick)

    @router.get("/workspaces/commons")
    async def commons_workspace(
        tick: str = Query("live"), fork_id: str | None = None,
        kind: str = Query("chronological"), limit: int = Query(50, ge=1, le=100),
    ):
        from world.commons import CommonsError
        as_of_tick = projection_tick(tick, fork_id)
        try:
            data = world.commons.public_overview(
                kind=kind, limit=limit, as_of_tick=as_of_tick)
        except CommonsError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        return workspace_envelope("commons", data, as_of_tick)

    @router.get("/workspaces/organizations")
    async def organizations_workspace(
        tick: str = Query("live"), fork_id: str | None = None,
    ):
        as_of_tick = projection_tick(tick, fork_id)
        return workspace_envelope(
            "organizations", build_organizations_workspace(store, as_of_tick=as_of_tick),
            as_of_tick)

    @router.get("/workspaces/markets")
    async def markets_workspace(tick: str = Query("live"), fork_id: str | None = None):
        as_of_tick = projection_tick(tick, fork_id)
        return workspace_envelope(
            "markets", build_markets_workspace(store, as_of_tick=as_of_tick), as_of_tick)

    @router.get("/workspaces/price-lab")
    async def price_lab_workspace(
        tick: str = Query("live"), fork_id: str | None = None,
        firm_id: int | None = Query(default=None, gt=0),
        window: int = Query(default=30, ge=1, le=90),
    ):
        as_of_tick = projection_tick(tick, fork_id)
        try:
            data = build_price_lab(store, as_of_tick=as_of_tick, firm_id=firm_id, window=window)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return workspace_envelope("price_lab", data, as_of_tick)

    @router.get("/workspaces/politics-law")
    async def politics_law_workspace(
        tick: str = Query("live"), fork_id: str | None = None,
    ):
        as_of_tick = projection_tick(tick, fork_id)
        return workspace_envelope(
            "politics_law", build_politics_law_workspace(store, as_of_tick=as_of_tick),
            as_of_tick)

    @router.get("/workspaces/experiments")
    async def experiments_workspace(
        tick: str = Query("live"), fork_id: str | None = None,
    ):
        as_of_tick = projection_tick(tick, fork_id)
        return workspace_envelope(
            "experiments", build_experiments_workspace(store, as_of_tick=as_of_tick),
            as_of_tick)

    @router.get("/city/conversations")
    async def city_conversations(
        tick: str = Query("live"), fork_id: str | None = None,
        limit: int = Query(60, ge=1, le=200),
        before_id: int | None = Query(None, ge=1),
    ):
        as_of_tick = projection_tick(tick, fork_id)
        principal, _ = projection_principal()
        return build_envelope(
            store, principal, "city.conversations",
            build_city_conversations(store, as_of_tick=as_of_tick, limit=limit, before_id=before_id),
            as_of_tick=as_of_tick,
        )
    @router.get("/urban-development")
    async def urban_development(tick: str = Query("live"), fork_id: str | None = None):
        as_of_tick = projection_tick(tick, fork_id)
        principal, _ = projection_principal()
        return build_envelope(store, principal, "urban.development",
                              world.economy.urban.projection(as_of_tick), as_of_tick=as_of_tick)


    @router.get("/civic/summary")
    async def civic_summary(
        tick: str = Query("live"), fork_id: str | None = None,
    ):
        as_of_tick = projection_tick(tick, fork_id)
        principal, _ = projection_principal()
        return build_envelope(
            store,
            principal,
            "civic.summary",
            world.economy.city.public_summary(as_of_tick),
            as_of_tick=as_of_tick,
        )

    @router.get("/civic/cases")
    async def civic_cases(
        tick: str = Query("live"), fork_id: str | None = None,
        agent_id: int | None = Query(default=None, gt=0),
    ):
        as_of_tick = projection_tick(tick, fork_id)
        principal, _ = projection_principal(agent_id=agent_id)
        data = world.economy.city.cases_for_viewer(
            principal.agent_id, as_of_tick)
        return build_envelope(
            store, principal, "civic.cases", data, as_of_tick=as_of_tick)

    @router.get("/agents/{agent_id}/attention")
    async def agent_attention(
        agent_id: int,
        viewer_agent_id: int = Query(gt=0),
        tick: str = Query("live"),
        fork_id: str | None = None,
    ):
        as_of_tick = projection_tick(tick, fork_id)
        if int(viewer_agent_id) != int(agent_id):
            raise HTTPException(
                status_code=403,
                detail="an agent may view only its own attention lanes",
            )
        principal, _ = projection_principal(agent_id=viewer_agent_id)
        data = world.economy.city.attention_projection(
            int(agent_id), as_of_tick)
        return build_envelope(
            store, principal, "agent.attention", data, as_of_tick=as_of_tick)

    @router.get("/operator/session")
    async def operator_session(x_operator_id: str = Header("local-operator")):
        return {"owner_id": x_operator_id, "csrf_token": csrf_token}

    @router.get("/operator/investigations")
    async def investigations(x_operator_id: str = Header("local-operator")):
        return {"items": operator_workspace.list_investigations(
            owner_id=x_operator_id, run_id=lineage(store)["run_id"])}

    @router.post("/operator/investigations")
    async def create_investigation(
        body: InvestigationCreateBody,
        x_operator_id: str = Header("local-operator"),
        x_csrf_token: str | None = Header(default=None),
    ):
        require_csrf(x_csrf_token)
        return operator_workspace.create_investigation(
            owner_id=x_operator_id, title=body.title, run_id=lineage(store)["run_id"],
            fork_id=body.fork_id, pinned_tick=body.pinned_tick,
            query=body.query, layout=body.layout)

    @router.get("/operator/investigations/{investigation_id}")
    async def investigation_detail(
        investigation_id: str, x_operator_id: str = Header("local-operator"),
    ):
        try:
            return operator_workspace.get_investigation(
                investigation_id, owner_id=x_operator_id)
        except WorkspaceNotFound as exc:
            raise HTTPException(status_code=404, detail="investigation not found") from exc

    @router.patch("/operator/investigations/{investigation_id}")
    async def update_investigation(
        investigation_id: str, body: InvestigationUpdateBody,
        x_operator_id: str = Header("local-operator"),
        x_csrf_token: str | None = Header(default=None),
    ):
        require_csrf(x_csrf_token)
        try:
            return operator_workspace.update_investigation(
                investigation_id, owner_id=x_operator_id,
                expected_version=body.expected_version, title=body.title,
                pinned_tick=body.pinned_tick, query=body.query, layout=body.layout)
        except WorkspaceConflict as exc:
            raise HTTPException(status_code=409, detail="investigation version conflict") from exc
        except WorkspaceNotFound as exc:
            raise HTTPException(status_code=404, detail="investigation not found") from exc

    @router.post("/operator/investigations/{investigation_id}/items")
    async def add_investigation_item(
        investigation_id: str, body: InvestigationItemBody,
        x_operator_id: str = Header("local-operator"),
        x_csrf_token: str | None = Header(default=None),
    ):
        require_csrf(x_csrf_token)
        try:
            return operator_workspace.add_item(
                investigation_id, owner_id=x_operator_id, item_kind=body.item_kind,
                stable_ref=body.stable_ref, note=body.note, label=body.label,
                color=body.color)
        except WorkspaceNotFound as exc:
            raise HTTPException(status_code=404, detail="investigation not found") from exc

    @router.post("/operator/investigations/{investigation_id}/hypotheses")
    async def add_investigation_hypothesis(
        investigation_id: str, body: HypothesisBody,
        x_operator_id: str = Header("local-operator"),
        x_csrf_token: str | None = Header(default=None),
    ):
        require_csrf(x_csrf_token)
        try:
            return operator_workspace.add_hypothesis(
                investigation_id, owner_id=x_operator_id,
                statement=body.statement, status=body.status)
        except WorkspaceNotFound as exc:
            raise HTTPException(status_code=404, detail="investigation not found") from exc

    @router.get("/operator/investigations/{investigation_id}/export")
    async def export_investigation(
        investigation_id: str, x_operator_id: str = Header("local-operator"),
    ):
        try:
            payload, markdown = operator_workspace.export(
                investigation_id, owner_id=x_operator_id)
        except WorkspaceNotFound as exc:
            raise HTTPException(status_code=404, detail="investigation not found") from exc
        return {"json": payload, "markdown": markdown}

    @router.get("/map")
    async def economic_map():
        regions = world.economy.regions.region_state()
        hidden_homes = hidden_home_place_ids(store, store.tick)
        core_agents = [dict(row) for row in store.query(
            "SELECT a.id,a.name,a.role,a.occupation,a.population_tier,a.region_id,"
            "CASE WHEN p.kind='licensing_office' THEN NULL ELSE ep.place_id END "
            "AS place_id,"
            "CASE WHEN p.kind='licensing_office' THEN NULL ELSE p.name END "
            "AS place_name,"
            "CASE WHEN p.kind='licensing_office' THEN r.x "
            "ELSE COALESCE(p.x,r.x) END AS x,"
            "CASE WHEN p.kind='licensing_office' THEN r.y "
            "ELSE COALESCE(p.y,r.y) END AS y "
            "FROM agents a LEFT JOIN regions r ON r.id=a.region_id "
            "LEFT JOIN effective_presence ep ON ep.agent_id=a.id "
            "AND ep.tick=? AND ep.slot='business' "
            "LEFT JOIN places p ON p.id=ep.place_id "
            "WHERE a.alive=1 AND "
            "(a.population_tier='core' OR a.pinned_core=1) ORDER BY a.id",
            (store.tick,))]
        redact_hidden_home_locations(store, core_agents, hidden_homes)
        firms = [dict(row) for row in store.query(
            "SELECT f.id,f.name,f.sector,f.status,f.region_id,f.currency_code,"
            "p.id AS place_id,p.name AS place_name,"
            "COALESCE(p.x,r.x) AS x,COALESCE(p.y,r.y) AS y "
            "FROM firms f LEFT JOIN regions r ON r.id=f.region_id "
            "LEFT JOIN places p ON p.owner_type='firm' AND p.owner_id=f.id "
            "AND p.kind='workplace' AND p.active=1 "
            "WHERE f.status<>'bankrupt' ORDER BY f.id")]
        flows = []
        for row in store.query(
            "SELECT id,origin_region_id AS source_region_id,destination_region_id AS target_region_id,"
            "'trade' AS kind,quantity AS magnitude,status FROM trade_shipments ORDER BY id DESC LIMIT 100"):
            flows.append(dict(row))
        for row in store.query(
            "SELECT id,origin_region_id AS source_region_id,destination_region_id AS target_region_id,"
            "'migration' AS kind,1 AS magnitude,status FROM migrations ORDER BY id DESC LIMIT 100"):
            flows.append(dict(row))
        return {
            "enabled": bool(world.economy.regions.enabled),
            "regions": regions,
            "core_agents": core_agents,
            "firms": firms,
            "flows": flows,
            "places": [place for place in world.economy.city.map_places(store.tick)
                       if place["id"] not in hidden_homes],
            "presence": [item for item in world.economy.city.map_presence(store.tick, public=True)
                         if item.get("place_id") not in hidden_homes],
            "civic": world.economy.city.public_summary(store.tick),
        }

    @router.get("/network")
    async def interaction_network(limit: int = Query(150, ge=1, le=500)):
        nodes = [dict(row) for row in store.query(
            "SELECT id,name,role,occupation,region_id,population_tier FROM agents "
            "WHERE alive=1 AND population_tier='core' ORDER BY id")]
        node_ids = {int(node["id"]) for node in nodes}
        edges = []
        for row in store.query("SELECT agent_a,agent_b,weight FROM social_ties ORDER BY weight DESC LIMIT ?", (limit * 4,)):
            if int(row["agent_a"]) in node_ids and int(row["agent_b"]) in node_ids:
                edges.append({"source": int(row["agent_a"]), "target": int(row["agent_b"]),
                              "kind": "social", "weight": float(row["weight"])})
                if len(edges) >= limit:
                    break
        return {"nodes": nodes, "edges": edges}

    @router.get("/legal")
    async def legal_projection(after_id: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200)):
        matters = store.query(
            "SELECT m.*,c.ruleset_key FROM legal_matters m "
            "LEFT JOIN contracts c ON c.id=m.contract_id "
            "WHERE m.id>? ORDER BY m.id LIMIT ?", (after_id, limit))
        page = _page(matters, limit)
        for item in page["items"]:
            item["requested_remedy"] = load_json(item.pop("requested_remedy_json", None), {})
            item["settlement"] = load_json(item.pop("settlement_json", None), None)
            relief = monetary_relief_as_of(store, item["id"], int(store.tick))
            if relief is not None:
                item["monetary_relief"] = relief
        page["contracts"] = [dict(row) for row in store.query(
            "SELECT id,contract_type,title,status,ruleset_key,jurisdiction,offered_tick,executed_tick FROM contracts "
            "ORDER BY id DESC LIMIT 100")]
        page["obligations"] = [dict(row) for row in store.query(
            "SELECT * FROM obligations WHERE status NOT IN ('performed','expired') ORDER BY due_tick,id LIMIT 100")]
        page["enabled"] = bool(world.economy.legal.enabled)
        return page

    @router.get("/politics")
    async def political_projection(after_id: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200)):
        from server.projections.workspaces import filter_public_bill_metadata

        state = world.economy.politics.state()
        current_tick = int(store.tick or 0)
        for bill in state.get("bills") or []:
            raw_meta = load_json(bill.get("metadata_json"), {})
            if isinstance(raw_meta, dict) and "lobbying_message_ids" in raw_meta:
                filtered = filter_public_bill_metadata(
                    store, raw_meta, config=getattr(world, "config", None), as_of_tick=current_tick
                )
                bill["metadata_json"] = json.dumps(filtered, sort_keys=True)
        activities = store.query(
            "SELECT * FROM lobbying_activities WHERE id>? ORDER BY id LIMIT ?", (after_id, limit))
        state["lobbying"] = _page(activities, limit)
        state["active_rules"] = [dict(row) for row in store.query(
            "SELECT * FROM policy_rules WHERE effective_tick<=? AND status='active' "
            "ORDER BY rule_key,effective_tick DESC", (store.tick,))]
        state["enabled"] = bool(world.economy.politics.enabled)
        state["institutional_actions_enabled"] = bool(
            world.config.get("llm", {}).get("institutional_role_purposes", False)
        )
        return state

    @router.get("/constitutional/revisions")
    async def constitutional_revisions_projection(
        tick: str = Query("live"),
        fork_id: str | None = None,
    ):
        from engine.packs.constitutional_rules import (
            GovernableParameterRegistry,
            build_rule_revision_markers,
        )
        from server.projections.workspaces import build_public_rule_revisions

        as_of_tick = projection_tick(tick, fork_id)
        principal, _ = projection_principal(as_of_tick=as_of_tick)
        revisions = build_public_rule_revisions(
            store,
            config=getattr(world, "config", None),
            as_of_tick=as_of_tick,
            principal=principal,
        )
        markers = build_rule_revision_markers(revisions)
        registry = GovernableParameterRegistry().describe()
        pol_cfg = (getattr(world, "config", None) or {}).get("political_model") or {}
        data = {
            "constitutional_sandbox_enabled": bool(
                pol_cfg.get("constitutional_sandbox", False) or bool(revisions)
            ),
            "revisions": revisions,
            "markers": markers,
            "registry": registry,
        }
        return build_envelope(
            store, principal, "constitutional.revisions", data, as_of_tick=as_of_tick
        )

    @router.get("/information")
    async def information_projection(after_id: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200)):
        items = store.query(
            "SELECT i.*,a.name AS author_name FROM information_items i LEFT JOIN agents a ON a.id=i.author_agent_id "
            "WHERE i.id>? ORDER BY i.id LIMIT ?", (after_id, limit))
        page = _page(items, limit)
        page["claims"] = [{**dict(row), "value": load_json(row["value_json"], None)}
                          for row in store.query("SELECT * FROM claims ORDER BY id DESC LIMIT 100")]
        page["exposure_count"] = int(store.scalar("SELECT COUNT(*) FROM information_exposures", default=0))
        return page

    @router.get("/startups")
    async def startup_projection():
        return {
            "term_sheets": [dict(row) for row in store.query("SELECT * FROM term_sheets ORDER BY id DESC LIMIT 100")],
            "funding_rounds": [dict(row) for row in store.query("SELECT * FROM funding_rounds ORDER BY id DESC LIMIT 100")],
            "ip_assets": [dict(row) for row in store.query("SELECT * FROM ip_assets ORDER BY id DESC LIMIT 100")],
            "mergers": [dict(row) for row in store.query("SELECT * FROM mergers ORDER BY id DESC LIMIT 100")],
            "disclosures": [dict(row) for row in store.query("SELECT * FROM firm_disclosures ORDER BY id DESC LIMIT 100")],
        }

    @router.get("/markets")
    async def market_projection():
        return {
            "orders": [dict(row) for row in store.query("SELECT * FROM orders ORDER BY id DESC LIMIT 100")],
            "trades": [dict(row) for row in store.query("SELECT * FROM trades ORDER BY id DESC LIMIT 100")],
            "fx_orders": [dict(row) for row in store.query("SELECT * FROM fx_orders ORDER BY id DESC LIMIT 100")],
            "fx_trades": [dict(row) for row in store.query("SELECT * FROM fx_trades ORDER BY id DESC LIMIT 100")],
            "circuit_breakers": [dict(row) for row in store.query(
                "SELECT * FROM events WHERE kind LIKE '%circuit%' ORDER BY id DESC LIMIT 50")],
        }

    @router.get("/datasets")
    async def dataset_provenance():
        manifests = [dict(row) for row in store.query(
            "SELECT * FROM dataset_manifests ORDER BY dataset_key")]
        for item in manifests:
            item["metadata"] = load_json(item.pop("metadata_json", None), {})
        targets = []
        for row in store.query(
                "SELECT c.id,c.dataset_manifest_id,c.target_key,c.unit,"
                "c.dimensions_json,d.dataset_key,"
                "json_type(c.value_json) AS value_type,"
                "CASE WHEN json_type(c.value_json) IN "
                "('integer','real','text','true','false','null') "
                "THEN json_extract(c.value_json,'$') END AS scalar_value,"
                "json_extract(c.value_json,'$.record_count') AS record_count,"
                "json_extract(c.value_json,'$.class_count') AS class_count,"
                "json_extract(c.value_json,'$.total_firms') AS total_firms "
                "FROM calibration_targets c "
                "JOIN dataset_manifests d ON d.id=c.dataset_manifest_id "
                "ORDER BY d.dataset_key,c.target_key,c.id"):
            item = dict(row)
            value_type = str(item.pop("value_type") or "unknown")
            scalar_value = item.pop("scalar_value")
            summary: dict[str, Any] = {"type": value_type}
            if value_type in {"integer", "real", "text", "true", "false", "null"}:
                summary["value"] = scalar_value
            for key in ("record_count", "class_count", "total_firms"):
                value = item.pop(key)
                if value is not None:
                    summary[key] = int(value)
            item["dimensions"] = load_json(item.pop("dimensions_json", None), {})
            item["value_summary"] = summary
            targets.append(item)
        calibration = store.query_one(
            "SELECT id,tick,payload_json FROM events "
            "WHERE kind='r21_calibration_applied' ORDER BY id DESC LIMIT 1")
        return {"manifests": manifests,
                "targets": targets,
                "scenarios": [dict(row) for row in store.query(
                    "SELECT * FROM scenario_packs ORDER BY id")],
                "r21_calibration": ({"event_id": int(calibration["id"]),
                                     "tick": int(calibration["tick"]),
                                     **load_json(calibration["payload_json"], {})}
                                    if calibration else None)}

    @router.get("/causal/{event_id}")
    async def causal_trace(event_id: int):
        from .projections.decisions import VISIBLE_FIRM_FINANCE_EVENT
        with store.transaction_lock():
            source = store.query_one(
                f"SELECT * FROM events WHERE id=? AND {VISIBLE_FIRM_FINANCE_EVENT}",
                (event_id, store.committed_tick))
        if not source:
            raise HTTPException(status_code=404, detail="event not found")
        claims = []
        for row in store.query("SELECT * FROM claims ORDER BY id"):
            refs = load_json(row["source_event_ids_json"], [])
            if event_id in refs:
                claims.append(dict(row))
        claim_ids = [int(row["id"]) for row in claims]
        exposures = []
        if claim_ids:
            marks = ",".join("?" for _ in claim_ids)
            exposures = [dict(row) for row in store.query(
                f"SELECT e.* FROM information_exposures e JOIN information_items i ON i.id=e.item_id "
                f"WHERE i.claim_id IN ({marks}) ORDER BY e.id", tuple(claim_ids))]
        proposals = []
        for row in store.query("SELECT * FROM action_proposals ORDER BY id"):
            if event_id in load_json(row["evidence_event_ids_json"], []):
                item = dict(row)
                item.pop("payload_json", None)
                proposals.append(item)
        with store.transaction_lock():
            outcomes = [dict(row) for row in store.query(
                "SELECT id,tick,phase,kind,subject_type,subject_id,importance,payload_json FROM events "
                f"WHERE id>? AND tick<=? AND {VISIBLE_FIRM_FINANCE_EVENT} ORDER BY id LIMIT 100",
                (event_id, int(source["tick"]) + 30, store.committed_tick))]
        source_item = dict(source)
        source_payload = load_json(source["payload_json"], {})
        from .projections.education import (PRIVATE_EVENT_TYPES, PRIVATE_ACTION_TYPES,
                                            is_private_education_event, is_private_housing_event, HOUSING_PRIVATE_ACTION_TYPES, private_action_receipt)
        from .projections.decisions import (observer_event_payload, is_private_bank_funding_event,
                                             is_private_firm_finance_event, redact_firm_finance_action_result)
        private_housing_source = is_private_housing_event(source["kind"], source_payload)
        private_bank_source = is_private_bank_funding_event(source["kind"], source_payload)
        if (source["kind"] == "typed_decision"
                or is_private_education_event(source["kind"], source_payload) or private_housing_source or private_bank_source
                or is_private_firm_finance_event(source["kind"], source_payload)):
            source_payload = observer_event_payload(source["kind"], source_payload)
            source_item.pop("payload_json", None)
        if source["kind"] in PRIVATE_EVENT_TYPES or private_housing_source:
            source_item.update(subject_id=None,subject_type=None)
        if private_housing_source or private_bank_source:
            return {"source_event": {**source_item, "payload": source_payload},
                    "claims": [], "exposures": [], "actions": [], "outcomes": []}
        for outcome in outcomes:
            outcome_payload = load_json(outcome.pop("payload_json"), {})
            if outcome["kind"] in PRIVATE_EVENT_TYPES or is_private_housing_event(outcome["kind"], outcome_payload):
                outcome.update(subject_id=None,subject_type=None)
        for proposal in proposals:
            if proposal["action_type"] in {"close_merger", "publish_disclosure"}:
                raw_result = load_json(proposal["result_json"], None)
                result = redact_firm_finance_action_result(store, proposal["action_type"], raw_result)
                if result is not raw_result:
                    proposal["result_json"] = json.dumps(result)
            if proposal["action_type"] in PRIVATE_ACTION_TYPES:
                _, result = private_action_receipt(proposal["action_type"], load_json(proposal["result_json"], None))
                proposal.update(result_json=json.dumps(result), rationale_summary=None)
                if proposal["action_type"] in HOUSING_PRIVATE_ACTION_TYPES:
                    proposal.update(actor_id=None)
        return {"source_event": {**source_item, "payload": source_payload},
                "claims": claims, "exposures": exposures, "actions": proposals, "outcomes": outcomes}

    @router.post("/god/action")
    async def god_action(body: GodActionBody):
        async with controller._control_lock:
            controller._require_mutable("God-mode action")
            if controller.is_running():
                raise HTTPException(status_code=409, detail="pause the run before injecting an action")
            if body.expected_tick != store.tick:
                raise HTTPException(status_code=409, detail=f"tick advanced to {store.tick}")
            action = dict(body.action)
            if body.rationale_summary:
                action["rationale_summary"] = body.rationale_summary[:500]
            executor = (
                getattr(getattr(world, "runtime", None), "executor", None)
                or ActionExecutor(world.economy)
            )
            try:
                with store.savepoint("god_mode_action"):
                    result = executor.execute_action(
                        store.tick, body.actor_id, action, phase="GOD_MODE")
                    ok, diag = world.economy.ledger.reconcile()
                    if not ok:
                        raise RuntimeError(f"god-mode action failed reconciliation: {diag}")
            except RuntimeError as exc:
                raise HTTPException(status_code=500, detail=str(exc)) from None
            store.commit()
            controller.projection_cache.clear()
            return {"tick": store.tick, "result": result}

    @router.post("/god/fork")
    async def god_fork(body: ForkBody):
        controller._require_mutable("God-mode fork")
        if controller.is_running() or body.expected_tick != store.tick:
            raise HTTPException(status_code=409, detail="pause at the expected tick before forking")
        checkpoint = await world.checkpoint_async(store.tick, reason="god_mode_fork")
        if not checkpoint:
            raise HTTPException(status_code=500, detail="checkpoint failed")
        from world.bootstrap import fork_run
        run_id = fork_run(str(checkpoint), data_dir=Path(store.path).parent)
        return {"parent_run_id": store.get_meta()["run_id"], "fork_tick": store.tick,
                "run_id": run_id, "checkpoint": checkpoint}

    app.include_router(router)
