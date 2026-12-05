"""Local operator study review; no run controls or public artifact paths."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import threading
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Header, HTTPException, Query, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from research.counterfactual_studio import (
    CounterfactualStudioError,
    DEFAULT_STUDIO_METRICS,
    SpendApprovalRequiredError,
    build_spec_from_preset,
    enforce_spend_boundary,
    run_counterfactual_study,
    studio_presets,
    verify_studio_bundle,
    _build_arm_config,
    _resolve_base_config,
)
from research.study_library import StudyLibrary
from research.study_jobs import LaunchRequest, PilotInputError, PilotRequest, PolicyLaunchRequest, PolicyPilotRequest, ResumeRequest, StudyJobs
from research.study_results import StudyArtifactError, StudyIdentityChanged
from server.projections.envelope import lineage, validate_fork, ProjectionRequestError

_STUDIO_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_STUDIO_EXPORT_ARTIFACTS: dict[str, tuple[str, str]] = {
    "report.md": ("report.md", "text/markdown; charset=utf-8"),
    "report.csv": ("report.csv", "text/csv; charset=utf-8"),
    "study-manifest.json": ("study-manifest.json", "application/json"),
    "replay_proofs.json": ("proofs/replay_proofs.json", "application/json"),
}


class ExportStudyBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    result_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    verification_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class StudioArmInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=64)
    label: str = Field(default="", max_length=120)
    description: str = Field(default="", max_length=500)
    config_overrides: dict[str, Any] = Field(default_factory=dict)
    shocks: list[dict[str, Any]] = Field(default_factory=list)
    treatment_variables: dict[str, Any] = Field(default_factory=dict)
    is_baseline: bool = False


class StudioRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preset_id: str = Field(min_length=1, max_length=80)
    study_id: str | None = Field(default=None, max_length=80)
    title: str | None = Field(default=None, max_length=160)
    seeds: int = Field(default=6, ge=2, le=20)
    ticks: int = Field(default=8, ge=3, le=30)
    max_workers: int = Field(default=2, ge=1, le=4)
    population_size: int | None = Field(default=None, ge=8, le=100)
    arms: list[StudioArmInput] | None = Field(default=None, min_length=1, max_length=4)
    metrics: list[str] | None = Field(default=None, min_length=1, max_length=12)


def install_research_routes(app, world, controller, *, csrf_token: str, workspace_path: Path) -> None:
    router = APIRouter(prefix="/api/v2/operator/research", tags=["local-research-evidence"])
    config = world.config.get("operator_research", {})
    root = Path(__file__).resolve().parents[1]
    library = StudyLibrary(data_root=Path(config.get("data_root", root / "data/studies")),
        out_dir=Path(config.get("out_dir", root / "reports/out")),
        export_root=workspace_path.parent / "research-exports")
    app.state.study_library = library
    jobs = StudyJobs(workspace_path.parent / "research-jobs", data_root=library.data_root, out_dir=library.out_dir,
        checkpoint_root=Path(config.get("checkpoint_root", root / "data/checkpoints")),
        policy_root=Path(config.get("policy_root", root / "data/policies")))
    app.state.study_jobs = jobs
    lock = threading.Lock()

    def authorize(token: str | None, run_id: str, fork_id: str | None, tick: str) -> dict:
        if controller.hosted_safe or not config.get("enabled", True):
            raise HTTPException(status_code=403, detail="Study library is available to the local operator only.")
        if not token or token != csrf_token:
            raise HTTPException(status_code=403, detail="Valid operator CSRF token required.")
        context = lineage(world.store)
        if run_id != context["run_id"] or tick != "live":
            raise HTTPException(status_code=409, detail="Study library requires the current local run context.")
        try:
            validate_fork(world.store, fork_id)
        except ProjectionRequestError as exc:
            raise HTTPException(status_code=409, detail="Run fork changed; refresh the workspace.") from exc
        return {"run_id": context["run_id"], "fork_id": context["fork_id"], "tick": "live"}

    async def read_work(function, *args):
        # The lock remains held by the worker even if its HTTP caller disconnects.
        def work():
            with lock:
                return function(*args)
        try:
            return await asyncio.to_thread(work)
        except StudyIdentityChanged as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Study or export not found.") from exc
        except PilotInputError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except (StudyArtifactError, OSError, ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail="Study evidence is unavailable, invalid or exceeds this interface's limits.") from exc

    @router.get("/studies")
    async def studies(run_id: str, response: Response, fork_id: str | None = None, tick: str = "live",
                      x_csrf_token: str | None = Header(default=None)):
        context = authorize(x_csrf_token, run_id, fork_id, tick)
        response.headers["Cache-Control"] = "private, no-store"
        catalog = await read_work(library.public_catalog)
        return {"contract": "operator-study-catalog-v1", "context": context, **catalog,
                "scope": "Saved studies on this local server; independent of the observed world.",
                "capabilities": {"verify": True, "compare": True, "private_export": True,
                                 "launch": True, "checkpoint_fork": True}}

    @router.get("/checkpoints")
    async def checkpoints(run_id: str, response: Response, fork_id: str | None = None, tick: str = "live",
                          x_csrf_token: str | None = Header(default=None)):
        context = authorize(x_csrf_token, run_id, fork_id, tick)
        response.headers["Cache-Control"] = "private, no-store"
        return {"context": context, **await read_work(jobs.checkpoint_catalog)}

    @router.get("/capabilities")
    async def capabilities(run_id: str, response: Response, fork_id: str | None = None, tick: str = "live",
                           x_csrf_token: str | None = Header(default=None)):
        context = authorize(x_csrf_token, run_id, fork_id, tick)
        response.headers["Cache-Control"] = "private, no-store"
        return {"context": context, **await read_work(jobs.launch_capabilities), **await read_work(jobs.active, context)}

    @router.post("/drafts/validate")
    async def validate(body: PilotRequest | PolicyPilotRequest, run_id: str, response: Response,
                       fork_id: str | None = None, tick: str = "live",
                       x_csrf_token: str | None = Header(default=None)):
        context = authorize(x_csrf_token, run_id, fork_id, tick)
        response.headers["Cache-Control"] = "private, no-store"
        return await read_work(jobs.validate, body, context)

    @router.get("/drafts/{draft_id}")
    async def draft(draft_id: str, run_id: str, response: Response,
                    fork_id: str | None = None, tick: str = "live",
                    x_csrf_token: str | None = Header(default=None)):
        context = authorize(x_csrf_token, run_id, fork_id, tick)
        response.headers["Cache-Control"] = "private, no-store"
        return await read_work(jobs.draft, draft_id, context)

    @router.post("/drafts/{draft_id}/launch", status_code=202)
    async def launch(draft_id: str, body: LaunchRequest | PolicyLaunchRequest, run_id: str, response: Response,
                     fork_id: str | None = None, tick: str = "live",
                     x_csrf_token: str | None = Header(default=None)):
        context = authorize(x_csrf_token, run_id, fork_id, tick)
        response.headers["Cache-Control"] = "private, no-store"
        return await read_work(jobs.launch, draft_id, body, context)

    @router.get("/jobs/{job_id}")
    async def job(job_id: str, run_id: str, response: Response,
                  fork_id: str | None = None, tick: str = "live",
                  x_csrf_token: str | None = Header(default=None)):
        context = authorize(x_csrf_token, run_id, fork_id, tick)
        response.headers["Cache-Control"] = "private, no-store"
        return await read_work(jobs.status, job_id, context)

    @router.post("/jobs/{job_id}/recover")
    async def recover(job_id: str, run_id: str, response: Response,
                      fork_id: str | None = None, tick: str = "live",
                      x_csrf_token: str | None = Header(default=None)):
        context = authorize(x_csrf_token, run_id, fork_id, tick)
        response.headers["Cache-Control"] = "private, no-store"
        return await read_work(jobs.recover, job_id, context)

    @router.post("/jobs/{job_id}/resume", status_code=202)
    async def resume(job_id: str, body: ResumeRequest, run_id: str, response: Response,
                     fork_id: str | None = None, tick: str = "live",
                     x_csrf_token: str | None = Header(default=None)):
        context = authorize(x_csrf_token, run_id, fork_id, tick)
        response.headers["Cache-Control"] = "private, no-store"
        return await read_work(jobs.resume, job_id, body, context)

    @router.get("/studies/{study_id}")
    async def study(study_id: str, run_id: str, response: Response,
                    result_sha256: str = Query(pattern=r"^[a-f0-9]{64}$"),
                    fork_id: str | None = None, tick: str = "live",
                    x_csrf_token: str | None = Header(default=None)):
        context = authorize(x_csrf_token, run_id, fork_id, tick)
        response.headers["Cache-Control"] = "private, no-store"
        view = await read_work(library.verify, study_id, result_sha256)
        if view["contract"] in {"operator-working-study-v1", "operator-policy-working-study-v1"}:
            view["operator_job"] = await read_work(jobs.for_study, study_id, context)
        return {"context": context, **view}

    @router.post("/studies/{study_id}/export")
    async def export(study_id: str, body: ExportStudyBody, run_id: str, response: Response,
                     fork_id: str | None = None, tick: str = "live",
                     x_csrf_token: str | None = Header(default=None)):
        context = authorize(x_csrf_token, run_id, fork_id, tick)
        response.headers["Cache-Control"] = "private, no-store"
        return {"context": context, **await read_work(library.export, study_id,
            body.result_sha256, body.verification_sha256)}

    @router.get("/exports/{token}")
    async def download(token: str, run_id: str, fork_id: str | None = None, tick: str = "live",
                       x_csrf_token: str | None = Header(default=None)):
        authorize(x_csrf_token, run_id, fork_id, tick)
        path = await read_work(library.download_path, token)
        return FileResponse(path, media_type="application/zip", filename=f"study-{token}.zip",
                            headers={"Cache-Control": "private, no-store"})

    # --- Phase 3B (MW-50): Parallel Counterfactual Studio local operator routes ---
    studio_root = Path(
        config.get("studio_root", workspace_path.parent / "counterfactual-studio")
    ).resolve()
    studio_root.mkdir(parents=True, exist_ok=True)
    app.state.counterfactual_studio_root = studio_root
    studio_lock = threading.Lock()
    studio_jobs: dict[str, dict[str, Any]] = {}

    def _studio_bundle_dir(study_id: str) -> Path:
        if not _STUDIO_ID_RE.match(study_id):
            raise HTTPException(status_code=422, detail="Invalid studio study_id.")
        candidate = (studio_root / study_id).resolve()
        try:
            candidate.relative_to(studio_root)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Invalid studio study path.") from exc
        return candidate

    def _list_studio_studies() -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        if not studio_root.is_dir():
            return items
        for child in sorted(studio_root.iterdir()):
            manifest_file = child / "study-manifest.json"
            if not child.is_dir() or not manifest_file.is_file():
                continue
            try:
                manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(manifest, dict):
                continue
            items.append({
                "study_id": manifest.get("study_id") or child.name,
                "title": manifest.get("title") or child.name,
                "description": manifest.get("description") or "",
                "created_at": manifest.get("created_at") or "",
                "design_commitment_sha256": manifest.get("design_commitment_sha256") or "",
                "bundle_sha256": manifest.get("bundle_sha256") or "",
                "counts": manifest.get("counts") or {},
                "r21_calibration": manifest.get("r21_calibration") or {"enabled": False},
                "execution_boundary": manifest.get("execution_boundary") or {},
            })
        items.sort(key=lambda r: (str(r.get("created_at", "")), str(r.get("study_id", ""))), reverse=True)
        return items

    def _active_studio_job() -> dict[str, Any] | None:
        with studio_lock:
            for item in studio_jobs.values():
                if item.get("status") == "running":
                    return dict(item)
        return None

    @router.get("/studio/presets")
    async def studio_presets_route(
        run_id: str,
        response: Response,
        fork_id: str | None = None,
        tick: str = "live",
        x_csrf_token: str | None = Header(default=None),
    ):
        context = authorize(x_csrf_token, run_id, fork_id, tick)
        response.headers["Cache-Control"] = "private, no-store"
        return {
            "contract": "counterfactual-studio-presets-v1",
            "context": context,
            "presets": list(studio_presets().values()),
            "default_metrics": list(DEFAULT_STUDIO_METRICS),
            "limits": {
                "min_seeds": 2,
                "max_seeds": 20,
                "min_ticks": 3,
                "max_ticks": 30,
                "max_arms": 4,
                "max_workers": 4,
                "paid_providers_allowed": False,
            },
        }

    @router.get("/studio/studies")
    async def studio_studies_list(
        run_id: str,
        response: Response,
        fork_id: str | None = None,
        tick: str = "live",
        x_csrf_token: str | None = Header(default=None),
    ):
        context = authorize(x_csrf_token, run_id, fork_id, tick)
        response.headers["Cache-Control"] = "private, no-store"
        items = await asyncio.to_thread(_list_studio_studies)
        return {
            "contract": "counterfactual-studio-catalog-v1",
            "context": context,
            "studies": items,
            "active_job": _active_studio_job(),
        }

    @router.get("/studio/studies/{study_id}")
    async def studio_study_detail(
        study_id: str,
        run_id: str,
        response: Response,
        fork_id: str | None = None,
        tick: str = "live",
        x_csrf_token: str | None = Header(default=None),
    ):
        context = authorize(x_csrf_token, run_id, fork_id, tick)
        response.headers["Cache-Control"] = "private, no-store"
        bundle_dir = _studio_bundle_dir(study_id)
        manifest_path = bundle_dir / "study-manifest.json"
        summary_path = bundle_dir / "summary.json"
        proofs_path = bundle_dir / "proofs" / "replay_proofs.json"
        if not manifest_path.is_file() or not summary_path.is_file():
            raise HTTPException(status_code=404, detail="Studio study not found.")

        def _load() -> dict[str, Any]:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            proofs = (
                json.loads(proofs_path.read_text(encoding="utf-8"))
                if proofs_path.is_file()
                else None
            )
            return {"manifest": manifest, "summary": summary, "replay_proofs": proofs}

        loaded = await asyncio.to_thread(_load)
        return {
            "contract": "counterfactual-studio-detail-v1",
            "context": context,
            **loaded,
        }

    @router.post("/studio/run", status_code=202)
    async def studio_run(
        body: StudioRunRequest,
        run_id: str,
        response: Response,
        fork_id: str | None = None,
        tick: str = "live",
        x_csrf_token: str | None = Header(default=None),
    ):
        context = authorize(x_csrf_token, run_id, fork_id, tick)
        response.headers["Cache-Control"] = "private, no-store"
        try:
            spec = build_spec_from_preset(
                body.preset_id,
                study_id=body.study_id,
                title=body.title,
                seeds=body.seeds,
                ticks=body.ticks,
                max_workers=body.max_workers,
                population_size=body.population_size,
                arms_override=[a.model_dump() for a in body.arms] if body.arms else None,
                metrics_override=body.metrics,
            )
            base_cfg = _resolve_base_config(spec)
            arm_cfgs = [
                _build_arm_config(base_cfg, arm, spec.common_shocks) for arm in spec.arms
            ]
            enforce_spend_boundary(spec, arm_cfgs)
        except SpendApprovalRequiredError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except CounterfactualStudioError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        bundle_dir = _studio_bundle_dir(spec.study_id)
        if bundle_dir.exists() and any(bundle_dir.iterdir()):
            raise HTTPException(
                status_code=409, detail=f"Studio study {spec.study_id!r} already exists."
            )

        job_id = f"studio-{uuid4().hex[:12]}"
        total_cells = len(spec.seeds) * len(spec.arms)
        job_record: dict[str, Any] = {
            "job_id": job_id,
            "study_id": spec.study_id,
            "title": spec.title,
            "status": "running",
            "completed_cells": 0,
            "total_cells": total_cells,
            "error": None,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "finished_at": None,
        }
        with studio_lock:
            if any(j.get("status") == "running" for j in studio_jobs.values()):
                raise HTTPException(
                    status_code=409,
                    detail="Another Counterfactual Studio job is already running on this server.",
                )
            studio_jobs[job_id] = job_record

        def _worker() -> None:
            def _on_progress(done: int, total: int, _row: dict[str, Any]) -> None:
                with studio_lock:
                    studio_jobs[job_id]["completed_cells"] = done
                    studio_jobs[job_id]["total_cells"] = total

            try:
                run_counterfactual_study(spec, output_dir=bundle_dir, progress_callback=_on_progress)
                with studio_lock:
                    studio_jobs[job_id]["status"] = "completed"
                    studio_jobs[job_id]["completed_cells"] = total_cells
                    studio_jobs[job_id]["finished_at"] = datetime.now(timezone.utc).isoformat()
            except Exception as exc:
                with studio_lock:
                    studio_jobs[job_id]["status"] = "failed"
                    studio_jobs[job_id]["error"] = f"{type(exc).__name__}: {exc}"
                    studio_jobs[job_id]["finished_at"] = datetime.now(timezone.utc).isoformat()

        threading.Thread(target=_worker, name=f"studio-{job_id}", daemon=True).start()
        return {
            "contract": "counterfactual-studio-job-v1",
            "context": context,
            "job": dict(job_record),
        }

    @router.get("/studio/jobs/{job_id}")
    async def studio_job_status(
        job_id: str,
        run_id: str,
        response: Response,
        fork_id: str | None = None,
        tick: str = "live",
        x_csrf_token: str | None = Header(default=None),
    ):
        context = authorize(x_csrf_token, run_id, fork_id, tick)
        response.headers["Cache-Control"] = "private, no-store"
        with studio_lock:
            rec = studio_jobs.get(job_id)
            if rec is None:
                raise HTTPException(status_code=404, detail="Studio job not found.")
            snapshot = dict(rec)
        return {
            "contract": "counterfactual-studio-job-v1",
            "context": context,
            "job": snapshot,
        }

    @router.post("/studio/studies/{study_id}/verify")
    async def studio_verify(
        study_id: str,
        run_id: str,
        response: Response,
        fork_id: str | None = None,
        tick: str = "live",
        x_csrf_token: str | None = Header(default=None),
    ):
        context = authorize(x_csrf_token, run_id, fork_id, tick)
        response.headers["Cache-Control"] = "private, no-store"
        bundle_dir = _studio_bundle_dir(study_id)
        if not (bundle_dir / "study-manifest.json").is_file():
            raise HTTPException(status_code=404, detail="Studio study not found.")
        report = await asyncio.to_thread(verify_studio_bundle, bundle_dir, verify_sqlite_rollups=True)
        return {
            "contract": "counterfactual-studio-verification-v1",
            "context": context,
            "verification": {k: v for k, v in report.items() if k != "bundle_dir"},
        }

    @router.get("/studio/studies/{study_id}/export/{artifact}")
    async def studio_export(
        study_id: str,
        artifact: str,
        run_id: str,
        fork_id: str | None = None,
        tick: str = "live",
        x_csrf_token: str | None = Header(default=None),
    ):
        authorize(x_csrf_token, run_id, fork_id, tick)
        if artifact not in _STUDIO_EXPORT_ARTIFACTS:
            raise HTTPException(status_code=404, detail="Unknown studio export artifact.")
        bundle_dir = _studio_bundle_dir(study_id)
        rel_path, media_type = _STUDIO_EXPORT_ARTIFACTS[artifact]
        target = (bundle_dir / rel_path).resolve()
        try:
            target.relative_to(bundle_dir)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="Export artifact not found.") from exc
        if not target.is_file():
            raise HTTPException(status_code=404, detail="Export artifact not found.")
        return FileResponse(
            target,
            media_type=media_type,
            filename=f"{study_id}-{artifact}",
            headers={"Cache-Control": "private, no-store"},
        )

    app.include_router(router)
