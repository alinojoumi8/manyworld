"""REST endpoints for Multiverse lineage browsing, branch diffing, and local forking."""
from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field

from engine.store import Store
from server.projections.branch_diff import build_branch_diff
from server.projections.envelope import (
    ProjectionRequestError,
    build_envelope,
    ordinary_principal_for_store,
    validate_fork,
)
from world.multiverse import (
    MAX_ADVANCE_TICKS,
    MAX_INTERVENTIONS,
    MAX_LABEL_LENGTH,
    MultiverseError,
    MultiverseNotFoundError,
    execute_prepared_fork,
    list_run_family,
    prepare_fork_snapshot,
    resolve_family_pair,
    validate_run_id,
)


class MultiverseForkBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fork_tick: int | None = Field(default=None, ge=0)
    label: str = Field(default="", max_length=MAX_LABEL_LENGTH)
    advance_ticks: int = Field(default=5, ge=0, le=MAX_ADVANCE_TICKS)
    interventions: list[dict[str, Any]] = Field(default_factory=list, max_length=MAX_INTERVENTIONS)
    policy_overrides: dict[str, Any] = Field(default_factory=dict)
    source_run_id: str | None = Field(default=None, max_length=128)
    create_control: bool = False


def install_multiverse_routes(app, world, controller, *, csrf_token: str) -> None:
    """Install read-only multiverse diff routes and local-only fork mutation."""
    router = APIRouter(prefix="/api/v2", tags=["multiverse"])
    store = world.store

    def _ordinary_principal(*, as_of_tick: int | None = None):
        return ordinary_principal_for_store(
            store, getattr(world, "config", None), as_of_tick=as_of_tick
        )

    def _reject_privileged_params(truth: bool, agent_id: int | None, disclosure_case_id: int | None) -> None:
        if truth or agent_id is not None or disclosure_case_id is not None:
            raise HTTPException(
                status_code=403,
                detail="Privileged truth/agent/disclosure overrides are not permitted on multiverse projections.",
            )

    @router.get("/branches")
    async def multiverse_branches(
        tick: str = "live",
        fork_id: str | None = None,
        truth: bool = False,
        agent_id: int | None = None,
        disclosure_case_id: int | None = None,
    ):
        _reject_privileged_params(truth, agent_id, disclosure_case_id)
        if tick != "live":
            raise HTTPException(
                status_code=400,
                detail="Branch family listing reflects current lineage state; pass tick=live.",
            )
        try:
            validate_fork(store, fork_id)
        except ProjectionRequestError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        family = await asyncio.to_thread(list_run_family, store)
        return build_envelope(
            store,
            _ordinary_principal(),
            "multiverse.branches",
            family,
            as_of_tick=int(store.tick),
        )

    @router.get("/branches/diff")
    async def multiverse_branch_diff(
        base_run_id: str = Query(..., min_length=1, max_length=128),
        branch_run_id: str = Query(..., min_length=1, max_length=128),
        tick: str = "live",
        fork_id: str | None = None,
        truth: bool = False,
        agent_id: int | None = None,
        disclosure_case_id: int | None = None,
    ):
        _reject_privileged_params(truth, agent_id, disclosure_case_id)
        try:
            validate_fork(store, fork_id)
            clean_base = validate_run_id(base_run_id)
            clean_branch = validate_run_id(branch_run_id)
        except (ProjectionRequestError, MultiverseError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if clean_base == clean_branch:
            raise HTTPException(
                status_code=400,
                detail="base_run_id and branch_run_id must be distinct branches.",
            )

        requested_tick: int | None = None
        if tick != "live":
            try:
                requested_tick = int(tick)
                if requested_tick < 0:
                    raise ValueError
            except ValueError as exc:
                raise HTTPException(
                    status_code=400,
                    detail="tick must be live or a non-negative integer",
                ) from exc

        def _compute_diff() -> dict[str, Any]:
            base_path, branch_path, lca_fork_tick, active_run_id = resolve_family_pair(
                store, clean_base, clean_branch
            )
            base_ro = Store(str(base_path), read_only=True)
            branch_ro = Store(str(branch_path), read_only=True)
            try:
                return build_branch_diff(
                    base_ro,
                    branch_ro,
                    None,
                    as_of_tick=requested_tick,
                    fork_tick=lca_fork_tick,
                    active_run_id=active_run_id,
                )
            finally:
                branch_ro.close()
                base_ro.close()

        try:
            diff_data = await asyncio.to_thread(_compute_diff)
        except MultiverseNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except MultiverseError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        # compare_tick is strictly <= min(base_tick, branch_tick), and envelope
        # as_of_tick stays within store.tick.
        as_of = min(int(store.tick), int(diff_data["compare_tick"]))
        return build_envelope(
            store,
            _ordinary_principal(as_of_tick=as_of),
            "branch.diff",
            diff_data,
            as_of_tick=as_of,
        )

    @router.post("/operator/branches/fork", status_code=201)
    async def multiverse_operator_fork(
        body: MultiverseForkBody,
        response: Response,
        x_csrf_token: str | None = Header(default=None),
    ):
        if bool(getattr(controller, "hosted_safe", False)):
            raise HTTPException(
                status_code=403,
                detail="Interactive multiverse forking is available to the local operator only.",
            )
        if not x_csrf_token or x_csrf_token != csrf_token:
            raise HTTPException(status_code=403, detail="Valid operator CSRF token required.")

        clean_source_id: str | None = None
        if body.source_run_id is not None:
            try:
                clean_source_id = validate_run_id(body.source_run_id)
            except MultiverseError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc

        active_run_id = str(store.get_meta()["run_id"])
        target_is_active = clean_source_id is None or clean_source_id == active_run_id
        is_running = getattr(controller, "is_running", lambda: False)
        control_lock = getattr(controller, "_control_lock", None)

        async def _prepare_pair() -> tuple[dict[str, Any], dict[str, Any] | None]:
            if target_is_active and is_running() and (
                body.fork_tick is None or body.fork_tick == int(store.tick)
            ):
                raise HTTPException(
                    status_code=409,
                    detail="Pause the live run before forking at the current tick, or choose a historical checkpoint tick.",
                )
            prepared_branch = await asyncio.to_thread(
                prepare_fork_snapshot,
                store,
                fork_tick=body.fork_tick,
                interventions=body.interventions,
                policy_overrides=body.policy_overrides,
                advance_ticks=body.advance_ticks,
                label=body.label,
                source_run_id=clean_source_id,
            )
            prepared_control: dict[str, Any] | None = None
            if body.create_control and body.advance_ticks > 0:
                try:
                    prepared_control = await asyncio.to_thread(
                        prepare_fork_snapshot,
                        store,
                        fork_tick=body.fork_tick,
                        interventions=(),
                        policy_overrides={},
                        advance_ticks=body.advance_ticks,
                        label=f"Baseline control @ Day {prepared_branch['resolved_fork_tick']}",
                        source_run_id=clean_source_id,
                    )
                except BaseException:
                    from world.multiverse import _cleanup_sqlite_files
                    _cleanup_sqlite_files(prepared_branch["tmp_path"])
                    raise
            return prepared_branch, prepared_control

        try:
            # Hold controller mutation lock ONLY during boundary validation + fast
            # SQLite snapshot copy; execute the child world step loop off-lock so
            # live Start/Pause/Stop controls are never blocked for 60 ticks.
            if control_lock is not None and target_is_active:
                async with control_lock:
                    prepared_branch, prepared_control = await _prepare_pair()
            else:
                prepared_branch, prepared_control = await _prepare_pair()

            try:
                branch_result = await asyncio.to_thread(execute_prepared_fork, prepared_branch)
            except BaseException:
                if prepared_control is not None:
                    from world.multiverse import _cleanup_sqlite_files
                    _cleanup_sqlite_files(prepared_control["tmp_path"])
                raise
            branch_db_path = branch_result.pop("db_path", None)
            control_result = None
            if prepared_control is not None:
                try:
                    control_result = await asyncio.to_thread(execute_prepared_fork, prepared_control)
                except BaseException:
                    if branch_db_path:
                        from pathlib import Path as _Path
                        from world.multiverse import _cleanup_sqlite_files
                        _cleanup_sqlite_files(_Path(branch_db_path))
                    raise
                control_result.pop("db_path", None)
            family = await asyncio.to_thread(list_run_family, store)
            payload = {
                "branch": branch_result,
                "control_branch": control_result,
                "family": family,
            }
        except HTTPException:
            raise
        except MultiverseNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (MultiverseError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from None

        response.headers["Cache-Control"] = "private, no-store"
        return payload

    app.include_router(router)
