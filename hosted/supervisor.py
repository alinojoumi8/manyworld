"""Tenant-scoped supervision for hosted simulation runs.

The simulator remains a one-``World``/one-SQLite-file application.  This
module composes several of those applications behind a small control-plane
protocol without changing local mode or putting replay-sensitive state in the
hosted catalog.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import os
import re
import shutil
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence, runtime_checkable
from uuid import UUID, uuid4

from engine.schema import SCHEMA_VERSION
from engine.semantics import semantics_version
from engine.storage_policy import StoragePolicy, StorageBudgetExceeded, database_bytes, directory_bytes
from observability import get_logger, log_event as operational_log
from hosted.artifacts import (
    ArtifactMetadata,
    ArtifactStore,
    FilesystemArtifactStore,
    publish_sqlite_snapshot,
    restore_sqlite_snapshot,
    validate_snapshot_artifact_key,
)
from world.bootstrap import open_run
from run_config import load_config
from server.app import create_app
from hosted.snapshot_retention import prune_local_snapshots
from hosted.worker_client import WorkerControllerProxy, WorkerProcessClient

logger = get_logger("hosted.supervisor")
_TERMINAL_RUN_STATUSES = frozenset({"stopped", "failed", "archived"})
_RETIRE_TASKS: set = set()


_PROFILE_SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
_RUN_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,159}$")
_SNAPSHOT_SEQUENCE_RE = re.compile(r"-s(?P<sequence>[0-9]{8})-[a-z]+\.sqlite3$")


class HostedRunError(RuntimeError):
    """Base class for hosted run lifecycle failures."""


class InvalidProfile(HostedRunError, ValueError):
    """The requested profile is not in the server-owned allowlist."""


class InvalidRunIdentifier(HostedRunError, ValueError):
    """A public run or tenant identifier was malformed."""


class RunCapacityExceeded(HostedRunError):
    """This supervisor has reached its configured in-memory run bound."""


class WriterLeaseUnavailable(HostedRunError):
    """Another process owns the run's writer lease."""


class WriterLeaseLost(HostedRunError):
    """The control-plane lease was lost while publishing a boundary."""


@runtime_checkable
class CatalogProtocol(Protocol):
    """The narrow catalog surface required by the supervisor.

    ``HostedCatalog`` implements this protocol.  Tests and embedders can use a
    transactionally equivalent in-memory implementation without importing
    PostgreSQL.
    """

    def create_run(self, tenant_id: Any, **kwargs: Any) -> Any: ...

    def get_run(self, tenant_id: Any, run_id: Any) -> Any | None: ...

    def list_runs(self, tenant_id: Any, *, limit: int = 100) -> Sequence[Any]: ...

    def list_active_runs(self) -> Sequence[Any]: ...

    def list_external_agents_for_run(
        self, tenant_id: Any, run_id: Any,
    ) -> Sequence[Any]: ...

    def acquire_writer_lease(
        self, tenant_id: Any, run_id: Any, *, owner: str, ttl_seconds: int
    ) -> Any | None: ...

    def renew_writer_lease(
        self,
        tenant_id: Any,
        run_id: Any,
        *,
        owner: str,
        token: Any,
        ttl_seconds: int,
    ) -> bool: ...

    def release_writer_lease(
        self, tenant_id: Any, run_id: Any, *, token: Any
    ) -> bool: ...

    def update_snapshot_pointer(
        self,
        tenant_id: Any,
        run_id: Any,
        *,
        lease_token: Any,
        object_key: str,
        sha256: str,
        size_bytes: int,
    ) -> bool: ...

    def update_run_status(
        self,
        tenant_id: Any,
        run_id: Any,
        status: str,
        *,
        lease_token: Any | None = None,
    ) -> Any | None: ...


def _record_value(record: Any, name: str, default: Any = None) -> Any:
    if isinstance(record, Mapping):
        return record.get(name, default)
    return getattr(record, name, default)


def _public_run_id(value: Any) -> str:
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise InvalidRunIdentifier("hosted run id must be a UUID") from exc


def _tenant_id(value: Any) -> str:
    # HostedCatalog uses UUID tenant ids.  Keeping the same invariant at the
    # filesystem boundary prevents aliases such as case variants or path-like
    # slugs from ever selecting a work directory.
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise InvalidRunIdentifier("hosted tenant id must be a UUID") from exc


def _owner_user_id(value: Any) -> str:
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise InvalidRunIdentifier("hosted owner user id must be a UUID") from exc


def _run_key(value: Any) -> str:
    candidate = str(value)
    if _RUN_KEY_RE.fullmatch(candidate) is None:
        raise InvalidRunIdentifier("catalog run key is not a safe local identifier")
    return candidate


def _profile_slug(value: Any) -> str:
    candidate = str(value)
    if _PROFILE_SLUG_RE.fullmatch(candidate) is None:
        raise InvalidProfile("profile slug must be a lowercase allowlist identifier")
    return candidate


@dataclass
class RunHandle:
    """One loaded tenant run and its independently scoped ASGI application or worker."""

    tenant_id: str
    public_run_id: str
    owner_user_id: str
    profile_slug: str
    work_dir: Path
    data_dir: Path
    world_run_id: str
    world: Any
    app: Any
    controller: Any
    lease_token: Any
    catalog_record: Any
    worker: WorkerProcessClient | None = None
    snapshot_sequence: int = 0
    snapshot_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    snapshot_tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    snapshot_errors: list[BaseException] = field(default_factory=list)
    snapshot_failed: bool = False
    observed_controller_task: asyncio.Task[Any] | None = None
    lease_task: asyncio.Task[Any] | None = None
    exit_task: asyncio.Task[Any] | None = None
    event_loop: asyncio.AbstractEventLoop | None = None
    lease_lost: bool = False
    closed: bool = False

    @property
    def database_path(self) -> Path:
        """Internal-only path used by snapshot code; never serialize this."""
        if self.world is not None:
            return Path(self.world.store.path)
        return self.data_dir / f"{self.world_run_id}.db"

    @property
    def worker_pid(self) -> int | None:
        return self.worker.pid if self.worker is not None else None

    @property
    def current_tick(self) -> int:
        if self.world is not None:
            return int(self.world.store.tick)
        if self.worker is not None:
            return int(self.worker.tick)
        return 0

    @property
    def current_world_status(self) -> str:
        if self.world is not None:
            return str(self.world.status)
        if self.worker is not None:
            return str(self.worker.world_status)
        return "paused"

    def status(self) -> dict[str, Any]:
        """Return a path-free status document safe for hosted APIs."""
        record = self.catalog_record
        return {
            "run_id": self.public_run_id,
            "tenant_id": self.tenant_id,
            "profile_slug": self.profile_slug,
            "status": str(_record_value(record, "status", self.current_world_status)),
            "tick": self.current_tick,
            "snapshot_failed": self.snapshot_failed,
            "snapshot": (
                {
                    "object_key": str(_record_value(record, "snapshot_object_key")),
                    "sha256": str(_record_value(record, "snapshot_sha256")),
                    "size_bytes": int(_record_value(record, "snapshot_size_bytes", 0)),
                }
                if _record_value(record, "snapshot_object_key")
                else None
            ),
        }


class HostedRunSupervisor:
    """Bounded owner of tenant-isolated ``World`` instances.

    Profiles are passed as an explicit slug-to-file/config mapping.  No request
    value is ever joined onto a profile path.  Public run ids are UUIDs generated
    inside this class; the simulator's own run key remains an implementation
    detail used only to locate its tenant-scoped SQLite file.
    """

    def __init__(
        self,
        catalog: CatalogProtocol,
        artifact_store: ArtifactStore,
        *,
        work_root: str | Path,
        profiles: Mapping[str, str | Path | Mapping[str, Any]],
        instance_id: str | None = None,
        max_loaded_runs: int = 32,
        lease_ttl_seconds: int = 60,
        snapshot_interval_ticks: int = 5,
        shutdown_grace_seconds: int = 30,
        checkpoint_root: str | Path | None = None,
        storage_policy: StoragePolicy | None = None,
        snapshot_keep_last: int = 0,
        streaming_backup: Any = None,
        worker_mode: str = "inprocess",
        worker_startup_timeout_seconds: float = 30.0,
        run_id_factory: Callable[[], UUID | str] = uuid4,
    ) -> None:
        if worker_mode not in {"inprocess", "process"}:
            raise ValueError("worker_mode must be 'inprocess' or 'process'")
        if not isinstance(max_loaded_runs, int) or isinstance(max_loaded_runs, bool):
            raise ValueError("max_loaded_runs must be an integer")
        if not (1 <= max_loaded_runs <= 1000):
            raise ValueError("max_loaded_runs must be between 1 and 1000")
        if not (5 <= int(lease_ttl_seconds) <= 3600):
            raise ValueError("lease_ttl_seconds must be between 5 and 3600")
        if not ((0 if streaming_backup is not None else 1) <= int(snapshot_interval_ticks) <= 1_000_000):
            raise ValueError("snapshot_interval_ticks requires streaming backup to disable full copies")
        if snapshot_keep_last and (type(snapshot_keep_last) is not int or snapshot_keep_last < 2
                                   or not isinstance(artifact_store, FilesystemArtifactStore)):
            raise ValueError("snapshot retention requires filesystem artifacts and at least two copies")
        if not (1 <= int(shutdown_grace_seconds) <= 3600):
            raise ValueError("shutdown_grace_seconds must be between 1 and 3600")
        resolved_instance_id = (
            f"hosted-supervisor-{uuid4().hex[:12]}"
            if instance_id is None
            else str(instance_id)
        )
        if not resolved_instance_id.strip() or len(resolved_instance_id) > 200:
            raise ValueError("instance_id must be 1 to 200 characters")
        if not profiles:
            raise ValueError("at least one hosted profile must be allowlisted")

        normalized_profiles: dict[str, str | Path | Mapping[str, Any]] = {}
        for slug, source in profiles.items():
            normalized = _profile_slug(slug)
            if normalized in normalized_profiles:
                raise ValueError(f"duplicate hosted profile slug: {normalized}")
            if isinstance(source, Mapping):
                normalized_profiles[normalized] = copy.deepcopy(dict(source))
            else:
                path = Path(source).resolve()
                if not path.is_file():
                    raise ValueError(f"hosted profile does not exist: {path}")
                normalized_profiles[normalized] = path

        self.catalog = catalog
        self.artifact_store = artifact_store
        self.work_root = Path(work_root).resolve()
        self.work_root.mkdir(parents=True, exist_ok=True)
        self.checkpoint_root = Path(checkpoint_root).resolve() if checkpoint_root is not None else None
        if self.checkpoint_root is not None:
            if self.checkpoint_root.is_relative_to(self.work_root) or self.work_root.is_relative_to(self.checkpoint_root):
                raise ValueError("checkpoint root must be separate from live runs")
            self.checkpoint_root.mkdir(parents=True, exist_ok=True)
        self.storage_policy = storage_policy
        self.snapshot_keep_last = snapshot_keep_last
        self.streaming_backup = streaming_backup
        self.worker_mode = worker_mode
        self.worker_startup_timeout_seconds = float(worker_startup_timeout_seconds)
        self.profiles = normalized_profiles
        self.instance_id = resolved_instance_id.strip()
        self.max_loaded_runs = max_loaded_runs
        self.lease_ttl_seconds = int(lease_ttl_seconds)
        self.snapshot_interval_ticks = int(snapshot_interval_ticks)
        self.shutdown_grace_seconds = int(shutdown_grace_seconds)
        self._run_id_factory = run_id_factory
        self._handles: dict[str, RunHandle] = {}
        self._pending_run_ids: set[str] = set()
        self._handles_lock = asyncio.Lock()
        self._closing = False
        self._worker_spawns: dict[str, int] = {"create": 0, "open": 0, "respawn": 0}
        self._worker_unexpected_exits: int = 0
        self._worker_lease_fences: int = 0
        self._crashed_run_ids: set[str] = set()

    def worker_metrics_snapshot(self) -> dict[str, Any]:
        """Return live supervision counters for Prometheus scraping and diagnostics."""
        handles = tuple(self._handles.values())
        active_workers = sum(
            1
            for handle in handles
            if not handle.closed and handle.worker is not None and handle.worker.alive
        )
        loaded_runs = sum(1 for handle in handles if not handle.closed)
        return {
            "worker_mode": self.worker_mode,
            "active_workers": active_workers,
            "loaded_runs": loaded_runs,
            "spawns": dict(self._worker_spawns),
            "unexpected_exits": self._worker_unexpected_exits,
            "lease_fences": self._worker_lease_fences,
        }

    @property
    def loaded_runs(self) -> tuple[RunHandle, ...]:
        return tuple(self._handles[key] for key in sorted(self._handles))

    def ready(self) -> bool:
        """Bounded, path-free readiness check used by the hosted app."""
        catalog_probe = getattr(self.catalog, "ready", None)
        try:
            catalog_ready = bool(catalog_probe and catalog_probe())
        except Exception:
            catalog_ready = False
        return (
            not self._closing
            and catalog_ready
            and self.work_root.is_dir()
            and os.access(self.work_root, os.R_OK | os.W_OK)
        )

    def list_runs(self, tenant_id: Any, *, limit: int = 100) -> Sequence[Any]:
        return self.catalog.list_runs(_tenant_id(tenant_id), limit=limit)

    def _load_profile(self, slug: Any) -> tuple[str, dict[str, Any]]:
        normalized = _profile_slug(slug)
        source = self.profiles.get(normalized)
        if source is None:
            raise InvalidProfile(f"profile is not allowlisted: {normalized}")
        if isinstance(source, Mapping):
            config = copy.deepcopy(dict(source))
        else:
            config = load_config(str(source))
        if not isinstance(config, dict):
            raise InvalidProfile(f"profile must load to a mapping: {normalized}")
        return normalized, config

    def _run_directories(self, tenant_id: str, public_run_id: str) -> tuple[Path, Path]:
        work_dir = self.work_root / "tenants" / tenant_id / "runs" / public_run_id
        resolved = work_dir.resolve()
        try:
            resolved.relative_to(self.work_root)
        except ValueError as exc:  # defensive even though both ids are UUIDs
            raise InvalidRunIdentifier("hosted run directory escapes work root") from exc
        data_dir = resolved / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        return resolved, data_dir

    @staticmethod
    def _snapshot_sequence(record: Any) -> int:
        key = _record_value(record, "snapshot_object_key")
        if not key:
            return 0
        match = _SNAPSHOT_SEQUENCE_RE.search(str(key))
        return int(match.group("sequence")) if match else 0

    def _bounded_config(self, config: dict[str, Any], work_dir: Path) -> dict[str, Any]:
        bounded = copy.deepcopy(config)
        bounded["checkpoint_dir"] = str(work_dir / "checkpoints")
        if self.checkpoint_root is not None:
            bounded["checkpoint_dir"] = str(self.checkpoint_root / work_dir.relative_to(self.work_root))
        if self.storage_policy is not None:
            bounded["storage_policy"] = self.storage_policy.as_dict()
        if self.streaming_backup is not None:
            # Explicit halt/stop checkpoints remain; Litestream provides the
            # periodic recovery stream without full per-tick duplication.
            bounded["checkpoint_every"] = 0
        bounded["report_dir"] = str(work_dir / "reports")
        # Hosted apps are addressed through the dispatcher; a profile cannot
        # opt a run into filesystem-serving behavior.
        bounded["hosted"] = True
        return bounded

    def _check_storage(self, tenant: str, *, additional_bytes: int = 0) -> None:
        if self.storage_policy is None:
            return
        self.storage_policy.check_free(self.work_root, additional_bytes=additional_bytes)
        roots = [self.work_root / "tenants" / tenant]
        if self.checkpoint_root is not None:
            roots.append(self.checkpoint_root / "tenants" / tenant)
        if isinstance(self.artifact_store, FilesystemArtifactStore):
            roots.append(self.artifact_store.root / "tenants" / tenant)
        total = sum(directory_bytes(root) for root in roots)
        limit = self.storage_policy.max_tenant_bytes
        if limit and total + additional_bytes > limit:
            raise StorageBudgetExceeded("tenant", total + additional_bytes, limit)

    def check_write_admission(self, handle: RunHandle) -> None:
        if self.storage_policy is not None:
            self.storage_policy.check_run(handle.database_path)
            self._check_storage(handle.tenant_id)

    def _remove_failed_work_dir(self, work_dir: Path) -> None:
        resolved = work_dir.resolve()
        try:
            resolved.relative_to(self.work_root)
        except ValueError as exc:
            raise InvalidRunIdentifier("refusing to remove work outside hosted root") from exc
        shutil.rmtree(resolved, ignore_errors=True)

    async def create_run(
        self,
        tenant_id: Any,
        owner_user_id: Any,
        profile_slug: str,
        display_name: str,
    ) -> RunHandle:
        """Create one paused run from an allowlisted server-owned profile."""
        if self._closing:
            raise HostedRunError("supervisor is shutting down")
        tenant = _tenant_id(tenant_id)
        owner = _owner_user_id(owner_user_id)
        slug, config = self._load_profile(profile_slug)
        name = str(display_name).strip()
        if not (1 <= len(name) <= 240):
            raise ValueError("display_name must be 1 to 240 characters")

        async with self._handles_lock:
            if len(self._handles) + len(self._pending_run_ids) >= self.max_loaded_runs:
                raise RunCapacityExceeded("hosted loaded-run limit reached")
            public_id = _public_run_id(self._run_id_factory())
            if public_id in self._handles or public_id in self._pending_run_ids:
                raise HostedRunError("run id factory returned a duplicate UUID")
            self._pending_run_ids.add(public_id)
            work_dir, data_dir = self._run_directories(tenant, public_id)

        world = None
        worker: WorkerProcessClient | None = None
        record = None
        lease_token = None
        try:
            await asyncio.to_thread(self._check_storage, tenant)
            bounded = self._bounded_config(config, work_dir)
            if self.worker_mode == "process":
                worker = await WorkerProcessClient.spawn(
                    mode="create",
                    config=bounded,
                    data_dir=data_dir,
                    snapshot_interval_ticks=self.snapshot_interval_ticks,
                    streaming_backup_enabled=self.streaming_backup is not None,
                    tenant_id=tenant,
                    public_run_id=public_id,
                    timeout_seconds=self.worker_startup_timeout_seconds,
                )
                self._worker_spawns["create"] += 1
                world_run_id = worker.world_run_id
                created_schema_version = worker.schema_version
            else:
                _, world, world_run_id = await asyncio.to_thread(
                    open_run, bounded, None, None, data_dir=data_dir
                )
                world.status = "paused"
                world.store.set_meta(status="paused")
                world.store.commit()
                meta = world.store.get_meta()
                created_schema_version = int(meta["schema_version"])
            record = await asyncio.to_thread(
                self.catalog.create_run,
                tenant,
                owner_user_id=owner,
                run_key=world_run_id,
                display_name=name,
                schema_version=created_schema_version,
                engine_semantics_version=semantics_version(bounded, default=2),
                catalog={
                    "profile_slug": slug,
                    "external_gateway_enabled": bool(
                        bounded.get("external_gateway", {}).get("enabled", False)
                    ),
                },
                run_id=UUID(public_id),
            )
            lease_token = await asyncio.to_thread(
                self.catalog.acquire_writer_lease,
                tenant,
                public_id,
                owner=self.instance_id,
                ttl_seconds=self.lease_ttl_seconds,
            )
            if lease_token is None:
                raise WriterLeaseUnavailable(f"writer lease unavailable for run {public_id}")
            updated = await asyncio.to_thread(
                self.catalog.update_run_status,
                tenant,
                public_id,
                "paused",
                lease_token=lease_token,
            )
            if updated is None:
                raise WriterLeaseLost(f"writer lease lost while creating run {public_id}")
            record = updated
            if worker is not None:
                handle = self._build_worker_handle(
                    tenant=tenant,
                    public_id=public_id,
                    owner=owner,
                    slug=slug,
                    work_dir=work_dir,
                    data_dir=data_dir,
                    world_run_id=world_run_id,
                    worker=worker,
                    lease_token=lease_token,
                    record=record,
                )
            else:
                handle = self._build_handle(
                    tenant=tenant,
                    public_id=public_id,
                    owner=owner,
                    slug=slug,
                    work_dir=work_dir,
                    data_dir=data_dir,
                    world_run_id=world_run_id,
                    world=world,
                    lease_token=lease_token,
                    record=record,
                )
            async with self._handles_lock:
                if len(self._handles) >= self.max_loaded_runs:
                    raise RunCapacityExceeded("hosted loaded-run limit reached")
                self._handles[public_id] = handle
            self.bind_event_loop(handle)
            self._start_lease_heartbeat(handle)
            await self.snapshot_boundary(handle, "pause")
            return handle
        except BaseException:
            if lease_token is not None:
                try:
                    await asyncio.to_thread(
                        self.catalog.release_writer_lease,
                        tenant,
                        public_id,
                        token=lease_token,
                    )
                except Exception:
                    pass
            if record is not None:
                try:
                    await asyncio.to_thread(
                        self.catalog.update_run_status,
                        tenant,
                        public_id,
                        "failed",
                        lease_token=None,
                    )
                except Exception:
                    pass
            if worker is not None:
                await worker.force_terminate()
            if world is not None:
                world.close()
            async with self._handles_lock:
                self._handles.pop(public_id, None)
            self._remove_failed_work_dir(work_dir)
            raise
        finally:
            async with self._handles_lock:
                self._pending_run_ids.discard(public_id)

    def _build_handle(
        self,
        *,
        tenant: str,
        public_id: str,
        owner: str,
        slug: str,
        work_dir: Path,
        data_dir: Path,
        world_run_id: str,
        world: Any,
        lease_token: Any,
        record: Any,
    ) -> RunHandle:
        app = create_app(world, hosted_safe=True)
        controller = app.state.run_controller
        handle = RunHandle(
            tenant_id=tenant,
            public_run_id=public_id,
            owner_user_id=owner,
            profile_slug=slug,
            work_dir=work_dir,
            data_dir=data_dir,
            world_run_id=world_run_id,
            world=world,
            app=app,
            controller=controller,
            lease_token=lease_token,
            catalog_record=record,
            snapshot_sequence=self._snapshot_sequence(record),
        )
        controller_tick = world.on_tick
        world.storage_guard = lambda: self._check_storage(tenant)

        def hosted_tick_boundary(tick: int, summary: dict[str, Any]) -> None:
            if controller_tick is not None:
                controller_tick(tick, summary)
            reason = "pause" if summary.get("paused") or summary.get("interrupted") else "tick"
            if summary.get("paused") == "storage":
                self._schedule_snapshot_threadsafe(handle, "storage")
                return  # preserve reserve instead of allocating a full copy
            if reason != "tick" or (self.snapshot_interval_ticks and int(tick) % self.snapshot_interval_ticks == 0):
                self._schedule_snapshot_threadsafe(handle, reason)

        world.on_tick = hosted_tick_boundary
        return handle

    def _build_worker_handle(
        self,
        *,
        tenant: str,
        public_id: str,
        owner: str,
        slug: str,
        work_dir: Path,
        data_dir: Path,
        world_run_id: str,
        worker: WorkerProcessClient,
        lease_token: Any,
        record: Any,
    ) -> RunHandle:
        return RunHandle(
            tenant_id=tenant,
            public_run_id=public_id,
            owner_user_id=owner,
            profile_slug=slug,
            work_dir=work_dir,
            data_dir=data_dir,
            world_run_id=world_run_id,
            world=None,
            app=None,
            controller=WorkerControllerProxy(worker),
            lease_token=lease_token,
            catalog_record=record,
            worker=worker,
            snapshot_sequence=self._snapshot_sequence(record),
        )

    async def get_handle(
        self, tenant_id: Any, run_id: Any, *, load: bool = True
    ) -> RunHandle | None:
        """Resolve within a tenant; foreign ids intentionally look missing."""
        tenant = _tenant_id(tenant_id)
        public_id = _public_run_id(run_id)
        handle = self._handles.get(public_id)
        if handle is not None:
            if handle.tenant_id != tenant or handle.closed:
                return None
            if handle.worker is not None and not handle.worker.alive:
                await self._handle_worker_crash(handle)
                handle = None
            else:
                if handle.lease_lost:
                    raise WriterLeaseLost(f"writer lease was lost for run {public_id}")
                self.bind_event_loop(handle)
                return handle
        record = await asyncio.to_thread(self.catalog.get_run, tenant, public_id)
        if record is None or not load:
            return None
        return await self._open_record(record)

    def _reconcile_external_connections(
        self, world: Any, tenant_id: str, public_run_id: str,
    ) -> None:
        """Fail closed on run-local identities missing from durable hosted state."""

        service = getattr(getattr(world, "runtime", None), "external", None)
        if service is None:
            return
        durable = self.catalog.list_external_agents_for_run(tenant_id, public_run_id)
        durable_by_local_id = {
            str(_record_value(record, "run_connection_id")): record
            for record in durable
        }
        reconciliation_owner = "hosted-reconciliation"
        local_connections = service.list_connections(
            tenant_id=tenant_id,
            owner_id=reconciliation_owner,
            admin=True,
        )
        for local in local_connections:
            local_id = str(local["id"])
            catalog_record = durable_by_local_id.get(local_id)
            catalog_status = (
                str(_record_value(catalog_record, "status", ""))
                if catalog_record is not None else ""
            )
            desired_status = (
                "revoked"
                if catalog_record is None or catalog_status == "revoked"
                else "suspended" if catalog_status == "suspended" else None
            )
            if desired_status is None or str(local.get("status")) == desired_status:
                continue
            service.update_connection(
                local_id,
                owner_id=reconciliation_owner,
                tenant_id=tenant_id,
                status=desired_status,
                admin=True,
            )

    async def _open_record(self, record: Any) -> RunHandle:
        tenant = _tenant_id(_record_value(record, "tenant_id"))
        public_id = _public_run_id(_record_value(record, "id"))
        owner = _owner_user_id(_record_value(record, "owner_user_id"))
        catalog_data = _record_value(record, "catalog", {}) or {}
        if not isinstance(catalog_data, Mapping):
            raise HostedRunError("run catalog metadata must be a mapping")
        slug = _profile_slug(catalog_data.get("profile_slug", ""))
        if slug not in self.profiles:
            raise InvalidProfile(f"stored profile is no longer allowlisted: {slug}")
        world_run_id = _run_key(_record_value(record, "run_key"))

        async with self._handles_lock:
            existing = self._handles.get(public_id)
            if existing is not None:
                return existing
            if public_id in self._pending_run_ids:
                raise WriterLeaseUnavailable(f"run {public_id} is already opening")
            if len(self._handles) + len(self._pending_run_ids) >= self.max_loaded_runs:
                raise RunCapacityExceeded("hosted loaded-run limit reached")
            self._pending_run_ids.add(public_id)
            work_dir, data_dir = self._run_directories(tenant, public_id)

        try:
            lease_token = await asyncio.to_thread(
                self.catalog.acquire_writer_lease,
                tenant,
                public_id,
                owner=self.instance_id,
                ttl_seconds=self.lease_ttl_seconds,
            )
        except BaseException:
            async with self._handles_lock:
                self._pending_run_ids.discard(public_id)
            raise
        if lease_token is None:
            async with self._handles_lock:
                self._pending_run_ids.discard(public_id)
            raise WriterLeaseUnavailable(f"writer lease unavailable for run {public_id}")

        world = None
        worker: WorkerProcessClient | None = None
        try:
            database = data_dir / f"{world_run_id}.db"
            if not database.is_file():
                await asyncio.to_thread(
                    self._restore_record_snapshot, record, tenant, public_id, world_run_id, data_dir
                )
            renewed = await asyncio.to_thread(
                self.catalog.renew_writer_lease, tenant, public_id,
                owner=self.instance_id, token=lease_token, ttl_seconds=self.lease_ttl_seconds)
            if not renewed:
                raise WriterLeaseLost("writer lease lost during recovery")
            operational = self._bounded_config({}, work_dir)
            if self.worker_mode == "process":
                durable_agents = await asyncio.to_thread(
                    self.catalog.list_external_agents_for_run, tenant, public_id
                )
                reconcile_payload = [
                    {
                        "run_connection_id": str(_record_value(item, "run_connection_id")),
                        "status": str(_record_value(item, "status", "")),
                    }
                    for item in durable_agents
                ]
                worker = await WorkerProcessClient.spawn(
                    mode="open",
                    config=operational,
                    data_dir=data_dir,
                    run_key=world_run_id,
                    snapshot_interval_ticks=self.snapshot_interval_ticks,
                    streaming_backup_enabled=self.streaming_backup is not None,
                    tenant_id=tenant,
                    public_run_id=public_id,
                    reconcile_external=reconcile_payload,
                    timeout_seconds=self.worker_startup_timeout_seconds,
                )
                if public_id in self._crashed_run_ids:
                    self._crashed_run_ids.discard(public_id)
                    self._worker_spawns["respawn"] += 1
                else:
                    self._worker_spawns["open"] += 1
                opened_run_id = worker.world_run_id
            else:
                _, world, opened_run_id = await asyncio.to_thread(
                    open_run, operational, world_run_id, None, data_dir=data_dir)
                world.config["checkpoint_dir"] = operational["checkpoint_dir"]
                world.config["report_dir"] = operational["report_dir"]
                if self.streaming_backup is not None:
                    world.checkpoint_every = 0
            if opened_run_id != world_run_id:
                raise HostedRunError("resumed simulator run key changed unexpectedly")
            recorded_schema = int(_record_value(record, "schema_version", SCHEMA_VERSION))
            update_schema = getattr(self.catalog, "update_run_schema_version", None)
            if recorded_schema < SCHEMA_VERSION and callable(update_schema):
                schema_synced = await asyncio.to_thread(
                    update_schema,
                    tenant,
                    public_id,
                    lease_token=lease_token,
                    schema_version=SCHEMA_VERSION,
                )
                if not schema_synced:
                    raise WriterLeaseLost(f"writer lease lost while updating schema for run {public_id}")
            if world is not None:
                await asyncio.to_thread(
                    self._reconcile_external_connections, world, tenant, public_id
                )
                world.status = "paused"
                world._pause_requested = False
                world._stop_requested = False
                world.store.set_meta(status="paused")
                world.store.commit()
            if str(_record_value(record, "status", "")) in _TERMINAL_RUN_STATUSES:
                # Reading a stopped run reopens its world for projections, but
                # must not relabel the catalog row: only a control transition
                # (written through snapshot_boundary) may do that, and a
                # terminal write here would also clear the lease just acquired.
                updated = record
            else:
                updated = await asyncio.to_thread(
                    self.catalog.update_run_status,
                    tenant,
                    public_id,
                    "paused",
                    lease_token=lease_token,
                )
                if updated is None:
                    raise WriterLeaseLost(f"writer lease lost while opening run {public_id}")
            if worker is not None:
                handle = self._build_worker_handle(
                    tenant=tenant,
                    public_id=public_id,
                    owner=owner,
                    slug=slug,
                    work_dir=work_dir,
                    data_dir=data_dir,
                    world_run_id=world_run_id,
                    worker=worker,
                    lease_token=lease_token,
                    record=updated,
                )
            else:
                handle = self._build_handle(
                    tenant=tenant,
                    public_id=public_id,
                    owner=owner,
                    slug=slug,
                    work_dir=work_dir,
                    data_dir=data_dir,
                    world_run_id=world_run_id,
                    world=world,
                    lease_token=lease_token,
                    record=updated,
                )
            async with self._handles_lock:
                existing = self._handles.get(public_id)
                if existing is not None:
                    if worker is not None:
                        await worker.force_terminate()
                    if world is not None:
                        world.close()
                    await asyncio.to_thread(
                        self.catalog.release_writer_lease,
                        tenant,
                        public_id,
                        token=lease_token,
                    )
                    self._pending_run_ids.discard(public_id)
                    return existing
                self._handles[public_id] = handle
                self._pending_run_ids.discard(public_id)
            self.bind_event_loop(handle)
            self._start_lease_heartbeat(handle)
            return handle
        except BaseException:
            if worker is not None:
                await worker.force_terminate()
            if world is not None:
                world.close()
            try:
                await asyncio.to_thread(
                    self.catalog.release_writer_lease,
                    tenant,
                    public_id,
                    token=lease_token,
                )
            except Exception:
                pass
            async with self._handles_lock:
                self._pending_run_ids.discard(public_id)
            raise

    def _restore_record_snapshot(
        self,
        record: Any,
        tenant: str,
        public_id: str,
        world_run_id: str,
        data_dir: Path,
    ) -> None:
        key = _record_value(record, "snapshot_object_key")
        if self.streaming_backup is not None:
            self._check_storage(tenant)
            self.streaming_backup.restore(
                data_dir / f"{world_run_id}.db", run_key=world_run_id,
                schema_version=int(_record_value(record, "schema_version", SCHEMA_VERSION)))
            return
        digest = _record_value(record, "snapshot_sha256")
        if not key or not digest:
            raise HostedRunError("run has no local database or durable snapshot")
        valid_key = validate_snapshot_artifact_key(str(key))
        expected_prefix = f"tenants/{tenant}/runs/{public_id}/snapshots/"
        if not valid_key.startswith(expected_prefix):
            raise HostedRunError("catalog snapshot pointer is outside this tenant/run scope")
        snapshot_id = Path(valid_key).stem
        restore_sqlite_snapshot(
            self.artifact_store,
            tenant_id=tenant,
            run_id=public_id,
            snapshot_id=snapshot_id,
            destination=data_dir / f"{world_run_id}.db",
            expected_sha256=str(digest),
            expected_schema_version=int(_record_value(record, "schema_version", SCHEMA_VERSION)),
        )

    async def recover_active_runs(self) -> tuple[RunHandle, ...]:
        """Convert pre-crash starting/running rows to paused and reload safely."""
        recovered: list[RunHandle] = []
        records = await asyncio.to_thread(self.catalog.list_active_runs)
        for record in records:
            if str(_record_value(record, "status")) not in {"starting", "running"}:
                continue
            try:
                # Acquire the writer lease before mutating durable status.
                # A healthy peer's running row must not be marked paused by a
                # second instance that cannot own it.
                recovered.append(await self._open_record(record))
            except WriterLeaseUnavailable:
                # A still-live peer owns the non-expired lease; leave both its
                # durable status and world untouched.
                continue
            except Exception as exc:
                # One unrecoverable run (removed profile, capacity, missing
                # snapshot) must not turn startup into an outage for every
                # tenant. Leave the row for the operator and keep recovering.
                operational_log(
                    logger, logging.ERROR, "hosted.recover.run_failed",
                    run_id=str(_record_value(record, "id", "")),
                    error_type=type(exc).__name__)
                continue
        return tuple(recovered)

    def bind_event_loop(self, handle: RunHandle) -> None:
        loop = asyncio.get_running_loop()
        handle.event_loop = loop
        handle.controller.loop = loop
        lease_task = handle.lease_task
        if lease_task is not None and lease_task.get_loop() is not loop:
            prior_loop = lease_task.get_loop()
            if not lease_task.done() and prior_loop.is_running():
                prior_loop.call_soon_threadsafe(lease_task.cancel)
            handle.lease_task = None
        self._start_lease_heartbeat(handle)
        if handle.worker is not None and not handle.closed:
            handle.worker.start_event_stream(
                on_boundary=lambda reason, _tick, _status: self._schedule_snapshot_threadsafe(
                    handle, reason
                )
            )
            self._start_worker_exit_watcher(handle)

    def _start_worker_exit_watcher(self, handle: RunHandle) -> None:
        if handle.worker is None or handle.closed:
            return
        loop = asyncio.get_running_loop()
        if handle.exit_task is not None:
            if not handle.exit_task.done() and handle.exit_task.get_loop() is loop:
                return
            prior_loop = handle.exit_task.get_loop()
            if not handle.exit_task.done() and prior_loop.is_running():
                prior_loop.call_soon_threadsafe(handle.exit_task.cancel)
            handle.exit_task = None

        async def watch_exit() -> None:
            assert handle.worker is not None
            rc = await handle.worker.wait_exit()
            if handle.closed:
                return
            operational_log(
                logger,
                logging.ERROR,
                "hosted.worker.exited_unexpectedly",
                run_id=handle.public_run_id,
                pid=handle.worker.pid,
                returncode=rc,
            )
            await self._handle_worker_crash(handle)

        handle.exit_task = asyncio.create_task(watch_exit())

    async def _handle_worker_crash(self, handle: RunHandle) -> None:
        if handle.closed:
            return
        handle.closed = True
        self._worker_unexpected_exits += 1
        self._crashed_run_ids.add(handle.public_run_id)
        if handle.worker is not None:
            await handle.worker.force_terminate()
        if handle.lease_task is not None:
            lease_task = handle.lease_task
            handle.lease_task = None
            task_loop = lease_task.get_loop()
            if task_loop is asyncio.get_running_loop() and not lease_task.done():
                lease_task.cancel()
                await asyncio.gather(lease_task, return_exceptions=True)
            elif not lease_task.done() and task_loop.is_running():
                task_loop.call_soon_threadsafe(lease_task.cancel)
        try:
            await asyncio.to_thread(
                self.catalog.release_writer_lease,
                handle.tenant_id,
                handle.public_run_id,
                token=handle.lease_token,
            )
        except Exception:
            pass
        async with self._handles_lock:
            if self._handles.get(handle.public_run_id) is handle:
                self._handles.pop(handle.public_run_id, None)

    def _schedule_snapshot_threadsafe(self, handle: RunHandle, reason: str) -> None:
        loop = handle.event_loop or handle.controller.loop
        if loop is None or not loop.is_running() or handle.closed or handle.snapshot_failed:
            return

        def schedule() -> None:
            if handle.closed or handle.snapshot_failed:
                return
            operation = (self._record_storage_pause(handle) if reason == "storage"
                         else self.snapshot_boundary(handle, reason))
            task = loop.create_task(operation)
            self._track_snapshot_task(handle, task)

        loop.call_soon_threadsafe(schedule)

    async def _record_storage_pause(self, handle: RunHandle) -> None:
        async with handle.snapshot_lock:
            record = await asyncio.to_thread(
                self.catalog.update_run_status, handle.tenant_id, handle.public_run_id,
                "paused", lease_token=handle.lease_token)
            if record is None:
                self._mark_lease_lost(handle)
                raise WriterLeaseLost("writer lease lost while recording storage pause")
            handle.catalog_record = record

    @staticmethod
    def _track_snapshot_task(handle: RunHandle, task: asyncio.Task[Any]) -> None:
        handle.snapshot_tasks.add(task)

        def completed(done: asyncio.Task[Any]) -> None:
            handle.snapshot_tasks.discard(done)
            if done.cancelled():
                return
            error = done.exception()
            if error is not None:
                handle.snapshot_errors.append(error)

        task.add_done_callback(completed)

    async def snapshot_boundary(
        self, handle: RunHandle, reason: str, *, manual: bool = False
    ) -> ArtifactMetadata:
        """Publish one immutable consistent snapshot and advance its pointer."""
        if reason not in {"tick", "pause", "stop"}:
            raise ValueError("snapshot reason must be tick, pause, or stop")
        if handle.closed:
            raise HostedRunError("cannot snapshot a closed run")
        if handle.lease_lost:
            raise WriterLeaseLost(
                f"writer lease was already lost for run {handle.public_run_id}"
            )
        if handle.snapshot_failed and not manual:
            raise HostedRunError("automatic snapshots are disabled after snapshot failure")
        async with handle.snapshot_lock:
            try:
                if self.storage_policy is not None:
                    await asyncio.to_thread(
                        self._check_storage, handle.tenant_id,
                        additional_bytes=2 * database_bytes(handle.database_path))
                handle.snapshot_sequence += 1
                tick = handle.current_tick
                snapshot_id = f"t{tick:012d}-s{handle.snapshot_sequence:08d}-{reason}"
                metadata = await asyncio.to_thread(
                    publish_sqlite_snapshot,
                    handle.database_path,
                    self.artifact_store,
                    tenant_id=handle.tenant_id,
                    run_id=handle.public_run_id,
                    snapshot_id=snapshot_id,
                    staging_directory=handle.work_dir / "snapshot-staging",
                    expected_schema_version=SCHEMA_VERSION,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                await self._record_snapshot_failure(handle)
                raise
            try:
                pointer_kwargs: dict[str, Any] = {
                    "lease_token": handle.lease_token,
                    "object_key": metadata.key,
                    "sha256": metadata.sha256,
                    "size_bytes": metadata.size_bytes,
                }
                params = inspect.signature(self.catalog.update_snapshot_pointer).parameters
                if "schema_version" in params or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                ):
                    pointer_kwargs["schema_version"] = SCHEMA_VERSION
                updated = await asyncio.to_thread(
                    self.catalog.update_snapshot_pointer,
                    handle.tenant_id,
                    handle.public_run_id,
                    **pointer_kwargs,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                await self._record_snapshot_failure(handle)
                raise
            if not updated:
                self._mark_lease_lost(handle)
                raise WriterLeaseLost(
                    f"writer lease lost while publishing run {handle.public_run_id}"
                )
            if self.snapshot_keep_last:
                try:
                    # Retain the writer lease through cleanup. Recording a
                    # stopped status below releases it to a possible successor.
                    await asyncio.to_thread(prune_local_snapshots, self.artifact_store,
                                            metadata.key, keep_last=self.snapshot_keep_last)
                except Exception as exc:
                    # The pointer already committed. A cleanup failure must not
                    # invalidate a good backup or hide it from the operator.
                    operational_log(logger, logging.WARNING, "hosted.storage.retention_failed",
                                    run_id=handle.public_run_id, error_type=type(exc).__name__)
            world_status = handle.current_world_status
            current_status = str(_record_value(handle.catalog_record, "status", ""))
            if reason == "stop" or world_status == "finished":
                status = "stopped"
            elif world_status in {"paused", "halted"} or (reason == "pause" and not manual):
                # A manual snapshot of a running world must not relabel it paused.
                status = "paused"
            else:
                status = "running"
            if (current_status in _TERMINAL_RUN_STATUSES
                    and world_status not in {"running", "finished"}):
                # A reopened terminal run stays terminal until a control
                # actually restarts it.
                status = current_status
            try:
                record = await asyncio.to_thread(
                    self.catalog.update_run_status,
                    handle.tenant_id,
                    handle.public_run_id,
                    status,
                    lease_token=handle.lease_token,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                await self._record_snapshot_failure(handle)
                raise
            if record is None:
                self._mark_lease_lost(handle)
                raise WriterLeaseLost(
                    f"writer lease lost while recording run {handle.public_run_id} status"
                )
            handle.catalog_record = record
            handle.snapshot_failed = False
            handle.snapshot_errors.clear()
        if status in _TERMINAL_RUN_STATUSES:
            # The catalog cleared the writer lease together with the terminal
            # status. Keeping the world loaded would make the next heartbeat
            # renewal fail and wedge every route behind ``WriterLeaseLost``;
            # retire the handle so a later request lazily reopens the run.
            self._retire_handle(handle)
        return metadata

    def _retire_handle(self, handle: RunHandle) -> None:
        if handle.closed:
            return
        task = asyncio.create_task(self.close_run(handle))
        _RETIRE_TASKS.add(task)
        task.add_done_callback(_RETIRE_TASKS.discard)

    async def _record_snapshot_failure(self, handle: RunHandle) -> None:
        if handle.snapshot_failed or handle.closed:
            return
        handle.snapshot_failed = True
        if handle.world is not None:
            handle.world.request_pause()
        elif handle.worker is not None and handle.worker.alive:
            try:
                await handle.worker.control("pause", {}, timeout=5.0)
            except Exception:
                handle.worker.kill_now()
        current = asyncio.current_task()
        for task in tuple(handle.snapshot_tasks):
            if task is not current and not task.done():
                task.cancel()
        try:
            record = await asyncio.to_thread(
                self.catalog.update_run_status,
                handle.tenant_id,
                handle.public_run_id,
                "snapshot_failed",
                lease_token=handle.lease_token,
            )
        except Exception:
            self._mark_lease_lost(handle)
            return
        if record is None:
            self._mark_lease_lost(handle)
            return
        handle.catalog_record = record

    async def drain_snapshots(self, handle: RunHandle | None = None) -> None:
        handles = (handle,) if handle is not None else self.loaded_runs
        # Tick callbacks can enqueue from another thread with call_soon_threadsafe.
        # Give those callbacks one loop turn before deciding the queue is empty.
        await asyncio.sleep(0)
        while True:
            tasks = tuple(
                task
                for item in handles
                for task in tuple(item.snapshot_tasks)
                if not task.done()
            )
            if not tasks:
                if any(item.snapshot_errors for item in handles):
                    for item in handles:
                        if item.snapshot_errors:
                            raise item.snapshot_errors.pop(0)
                return
            await asyncio.gather(*tasks, return_exceptions=True)

    def observe_control(self, handle: RunHandle, inner_path: str, method: str) -> None:
        """Attach boundary persistence after a delegated control request."""
        if method.upper() != "POST":
            return
        if inner_path not in {"/api/run/start", "/api/run/pause", "/api/run/stop"}:
            return
        if handle.worker is not None:
            # Isolated workers emit explicit _worker_boundary events over their
            # internal NDJSON stream on tick, pause, and stop transitions.
            return
        task = handle.controller.task
        if task is not None and not task.done():
            if handle.observed_controller_task is task:
                return
            handle.observed_controller_task = task

            async def after_world() -> None:
                try:
                    await asyncio.shield(task)
                finally:
                    current = asyncio.current_task()
                    pending = tuple(
                        snapshot
                        for snapshot in handle.snapshot_tasks
                        if snapshot is not current and not snapshot.done()
                    )
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
                    reason = "stop" if handle.world.status == "finished" else "pause"
                    await self.snapshot_boundary(handle, reason)

            watcher = asyncio.create_task(after_world())
            self._track_snapshot_task(handle, watcher)
            return
        reason = "stop" if inner_path == "/api/run/stop" else "pause"
        if inner_path != "/api/run/start":
            self._schedule_snapshot_threadsafe(handle, reason)

    def _start_lease_heartbeat(self, handle: RunHandle) -> None:
        if handle.lease_task is not None or handle.closed or handle.lease_lost:
            return

        async def heartbeat() -> None:
            interval = max(1.0, self.lease_ttl_seconds / 3)
            loop = asyncio.get_running_loop()
            last_renewed = loop.time()
            while not handle.closed:
                await asyncio.sleep(interval)
                try:
                    renewed = await asyncio.to_thread(
                        self.catalog.renew_writer_lease,
                        handle.tenant_id,
                        handle.public_run_id,
                        owner=self.instance_id,
                        token=handle.lease_token,
                        ttl_seconds=self.lease_ttl_seconds,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # A transient catalog error is not lease loss while the TTL
                    # still has room; retry until it genuinely can expire. Only
                    # then must controls stop, or another supervisor could
                    # acquire the run while this world continues writing.
                    if loop.time() - last_renewed < self.lease_ttl_seconds - interval:
                        continue
                    self._mark_lease_lost(handle)
                    return
                if not renewed:
                    self._mark_lease_lost(handle)
                    return
                last_renewed = loop.time()

        handle.lease_task = asyncio.create_task(heartbeat())

    def _mark_lease_lost(self, handle: RunHandle) -> None:
        was_lost = handle.lease_lost
        handle.lease_lost = True
        if handle.world is not None:
            handle.world.request_pause()
        if handle.worker is not None:
            if not was_lost:
                self._worker_lease_fences += 1
            handle.worker.kill_now()

    async def close_run(self, handle: RunHandle) -> None:
        if handle.closed:
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.shutdown_grace_seconds

        def remaining() -> float:
            return max(0.001, deadline - loop.time())

        if handle.worker is not None:
            # Cancel exit watcher before intentional shutdown so it is not
            # misclassified as a crash.
            if handle.exit_task is not None and not handle.exit_task.done():
                exit_loop = handle.exit_task.get_loop()
                if exit_loop is loop:
                    handle.exit_task.cancel()
                    await asyncio.gather(handle.exit_task, return_exceptions=True)
                elif exit_loop.is_running():
                    exit_loop.call_soon_threadsafe(handle.exit_task.cancel)
                handle.exit_task = None
            await handle.worker.shutdown(timeout_seconds=remaining())
        else:
            controller_task = handle.controller.task
            if controller_task is not None and not controller_task.done():
                handle.world.request_pause()
                try:
                    await asyncio.wait_for(
                        asyncio.shield(controller_task), timeout=remaining()
                    )
                except asyncio.TimeoutError:
                    controller_task.cancel()
                    await asyncio.gather(controller_task, return_exceptions=True)
        try:
            if not handle.lease_lost:
                await asyncio.wait_for(self.drain_snapshots(handle), timeout=remaining())
                terminal = str(_record_value(handle.catalog_record, "status", "")) == "stopped"
                if not handle.closed and not terminal:
                    await asyncio.wait_for(
                        self.snapshot_boundary(
                            handle,
                            "stop" if handle.current_world_status == "finished" else "pause",
                        ),
                        timeout=remaining(),
                    )
        finally:
            handle.closed = True
            current = asyncio.current_task()
            pending_snapshots = tuple(
                task
                for task in handle.snapshot_tasks
                if task is not current and not task.done()
            )
            for task in pending_snapshots:
                task.cancel()
            if pending_snapshots:
                await asyncio.gather(*pending_snapshots, return_exceptions=True)
            if handle.exit_task is not None:
                exit_task = handle.exit_task
                exit_loop = exit_task.get_loop()
                if exit_loop is asyncio.get_running_loop() and not exit_task.done():
                    exit_task.cancel()
                    await asyncio.gather(exit_task, return_exceptions=True)
                elif not exit_task.done() and exit_loop.is_running():
                    exit_loop.call_soon_threadsafe(exit_task.cancel)
                handle.exit_task = None
            if handle.lease_task is not None:
                lease_task = handle.lease_task
                task_loop = lease_task.get_loop()
                if task_loop is asyncio.get_running_loop():
                    lease_task.cancel()
                    await asyncio.gather(lease_task, return_exceptions=True)
                elif not lease_task.done() and task_loop.is_running():
                    task_loop.call_soon_threadsafe(lease_task.cancel)
                handle.lease_task = None
            await asyncio.to_thread(
                self.catalog.release_writer_lease,
                handle.tenant_id,
                handle.public_run_id,
                token=handle.lease_token,
            )
            if handle.worker is not None:
                await handle.worker.force_terminate()
            if handle.world is not None:
                handle.world.close()
            async with self._handles_lock:
                self._handles.pop(handle.public_run_id, None)

    async def export_season_archive(
        self,
        handle: RunHandle,
        output_dir: str | Path,
        *,
        season_title: str = "AgentsCity Season",
    ) -> dict[str, Any]:
        """Export a verifiable, read-only season-end `.world` archive (SQLite + Parquet + Dossier)."""
        import hashlib
        import json as _json
        import sqlite3
        import tempfile
        from research.export_bundle import export_bundle
        from research.hashing import canonical_hashes
        from world.narrative_director import build_season_broadcast, render_dossier_html

        target = Path(output_dir).resolve()
        source_db = handle.database_path.resolve()
        if not source_db.is_file():
            raise HostedRunError("season database file does not exist")
        if target == source_db or source_db.is_relative_to(target):
            raise HostedRunError("season archive output directory may not equal or contain source database")
        if target.exists():
            raise HostedRunError(f"season archive destination already exists: {target}")

        def _export_sync() -> dict[str, Any]:
            target.parent.mkdir(parents=True, exist_ok=True)
            stage = Path(tempfile.mkdtemp(prefix=".manyworld-season-archive-", dir=str(target.parent)))
            try:
                archived_db = stage / "source.db"
                src = sqlite3.connect(f"file:{source_db}?mode=ro", uri=True)
                try:
                    dst = sqlite3.connect(str(archived_db))
                    try:
                        src.backup(dst)
                        dst.execute("PRAGMA journal_mode=DELETE")
                        dst.commit()
                    finally:
                        dst.close()
                finally:
                    src.close()

                conn = sqlite3.connect(f"file:{archived_db}?mode=ro", uri=True)
                conn.row_factory = sqlite3.Row
                try:
                    meta_row = conn.execute(
                        "SELECT tick, active_tick FROM run_meta WHERE id=1"
                    ).fetchone()
                    if meta_row is None:
                        raise HostedRunError("season database is missing run_meta row")
                    if meta_row["active_tick"] is not None:
                        raise HostedRunError(
                            f"cannot export season archive during in-progress tick {meta_row['active_tick']}"
                        )
                    hashes = canonical_hashes(conn)
                    broadcast = build_season_broadcast(conn, season_title=season_title)
                    research_tmp = stage / "_research_tmp"
                    research_tmp.mkdir()
                    published_research = export_bundle(conn, research_tmp)
                    research_manifest = _json.loads(
                        (published_research / "manifest.json").read_text(encoding="utf-8")
                    )
                finally:
                    conn.close()

                shutil.move(str(published_research), str(stage / "research-bundle"))
                shutil.rmtree(research_tmp, ignore_errors=True)

                dossier = broadcast["dossier"]
                (stage / "broadcast.json").write_text(
                    _json.dumps(broadcast, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                (stage / "daily-dossier.html").write_text(
                    render_dossier_html(dossier), encoding="utf-8"
                )
                db_hasher = hashlib.sha256()
                with archived_db.open("rb") as db_fp:
                    for chunk in iter(lambda: db_fp.read(1024 * 1024), b""):
                        db_hasher.update(chunk)
                db_sha = db_hasher.hexdigest()
                manifest_core = {
                    "format": "manyworld-season-archive-v1",
                    "season_title": season_title,
                    "public_run_id": handle.public_run_id,
                    "world_run_id": handle.world_run_id,
                    "tick": int(broadcast["season"]["tick"]),
                    "authoritative_sha256": str(hashes["authoritative_sha256"]),
                    "research_bundle_sha256": str(research_manifest["bundle_sha256"]),
                    "dossier_sha256": str(dossier["dossier_sha256"]),
                    "source_db_sha256": db_sha,
                    "ledger_reconciled": bool(broadcast["season"]["ledger_reconciled"]),
                }
                archive_sha = hashlib.sha256(
                    _json.dumps(manifest_core, sort_keys=True, separators=(",", ":")).encode("utf-8")
                ).hexdigest()
                manifest = {**manifest_core, "archive_sha256": archive_sha}
                (stage / "season-manifest.json").write_text(
                    _json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                os.replace(stage, target)
                return manifest
            finally:
                if stage.exists():
                    shutil.rmtree(stage, ignore_errors=True)

        async with handle.snapshot_lock:
            return await asyncio.to_thread(_export_sync)

    async def shutdown(self) -> None:
        if self._closing:
            return
        self._closing = True
        results = await asyncio.gather(
            *(self.close_run(handle) for handle in self.loaded_runs),
            return_exceptions=True,
        )
        failures = [result for result in results if isinstance(result, BaseException)]
        if failures:
            # Every run got its chance to snapshot and release its lease
            # before the first failure surfaces.
            raise failures[0]


# Short alias for hosted factories and operators.
HostedSupervisor = HostedRunSupervisor
