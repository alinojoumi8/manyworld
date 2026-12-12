"""Run store: a thin, typed wrapper over one SQLite file per run.

Higher-level logic (ledger, markets, world loop) lives elsewhere; this class owns
connection setup, the append-only `events` spine, and small query helpers so the
rest of the code never writes raw SQL boilerplate.
"""
from __future__ import annotations

import gc
import json
import os
import sqlite3
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from .schema import SCHEMA_VERSION, assert_schema_compatible, initialize_schema
from .payloads import configure_payload_reads, pack_payload


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _quote_identifier(identifier: str) -> str:
    """Return a safely quoted SQL identifier.

    Run databases are deliberately portable artifacts, and replay re-inserts
    rows whose column names come from the source database's schema. Quoting
    every interpolated identifier keeps a crafted source schema from breaking
    out of the INSERT/UPDATE statement shape.
    """
    return '"' + str(identifier).replace('"', '""') + '"'


def open_read_only_connection(
        path: str, *, check_same_thread: bool = False,
        require_closed: bool = False) -> sqlite3.Connection:
    """Open an existing SQLite database without permitting file mutations."""
    # The default must include committed WAL content from active recordings.
    # A caller that owns a closed, hash-bound artifact can explicitly require
    # no sidecars and avoid creating WAL/SHM files during evidence inspection.
    if require_closed:
        source = Path(path).absolute()
        if (source != source.resolve() or not source.is_file() or source.stat().st_nlink != 1
                or any(Path(str(source) + suffix).exists() for suffix in ("-wal", "-shm", "-journal"))):
            raise ValueError("closed recorded source must be standalone without SQLite sidecars")
    uri = f"{Path(path).resolve().as_uri()}?mode=ro&cache=private"
    if require_closed:
        uri += "&immutable=1"
    conn = sqlite3.connect(
        uri, uri=True, isolation_level=None,
        check_same_thread=check_same_thread,
        # Recorded-source connections are low-volume and short-lived.  Avoid
        # CPython's statement cache so close() finalizes every prepared
        # statement immediately; otherwise Python 3.11 on Windows can retain
        # a source-file handle until a later GC cycle after an exact replay.
        cached_statements=0)
    try:
        configure_payload_reads(conn)
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        assert_schema_compatible(conn)
        return conn
    except BaseException:
        conn.close()
        raise


class ReadOnlyReplaySnapshot:
    """A transactionally consistent private copy of a replay source.

    CPython 3.11's Windows SQLite wrapper can retain a read handle after a
    connection has been closed, which prevents operators from rotating or
    archiving the recorded source.  Replays on Windows therefore query a
    private SQLite-backup copy.  The source handle exists only while the
    backup is made, and committed WAL content is included by SQLite itself.
    """

    def __init__(self, source_path: str, *, require_closed: bool = False):
        self.source_path = str(Path(source_path).resolve())
        self.path: Path | None = None
        self.conn: sqlite3.Connection | None = None
        self._closed = False

        temp_dir = os.environ.get("AGENT_ECONOMY_TEMP_DIR") or None
        if temp_dir:
            Path(temp_dir).mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix="agent-economy-replay-", suffix=".sqlite3", dir=temp_dir)
        os.close(descriptor)
        self.path = Path(temporary_name)
        source: sqlite3.Connection | None = None
        snapshot: sqlite3.Connection | None = None
        try:
            source = open_read_only_connection(source_path, require_closed=require_closed)
            snapshot = sqlite3.connect(
                str(self.path), isolation_level=None, check_same_thread=False,
                cached_statements=0)
            source.backup(snapshot)
            configure_payload_reads(snapshot)
            snapshot.execute("PRAGMA query_only = ON").close()
            snapshot.execute("PRAGMA foreign_keys = ON").close()
            snapshot.execute("PRAGMA busy_timeout = 5000").close()
            assert_schema_compatible(snapshot)
            self.conn = snapshot
            snapshot = None
        except BaseException:
            if snapshot is not None:
                snapshot.close()
            self._remove_files(strict=False)
            raise
        finally:
            if source is not None:
                source.close()
            # Drop the final wrapper reference before returning.  This is the
            # compatibility barrier for Windows CPython builds whose sqlite3
            # finalizers otherwise lag behind Connection.close().
            source = None
            gc.collect()

    def _remove_files(self, *, strict: bool) -> None:
        if self.path is None:
            return
        last_error: PermissionError | None = None
        for attempt in range(5):
            try:
                for candidate in (
                        self.path.with_name(self.path.name + "-wal"),
                        self.path.with_name(self.path.name + "-shm"),
                        self.path):
                    candidate.unlink(missing_ok=True)
                return
            except PermissionError as exc:
                last_error = exc
                gc.collect()
                if attempt < 4:
                    time.sleep(0.01)
        if strict and last_error is not None:
            raise last_error

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        connection = self.conn
        self.conn = None
        if connection is not None:
            connection.close()
        connection = None
        gc.collect()
        self._remove_files(strict=True)

    def __enter__(self) -> "ReadOnlyReplaySnapshot":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()


_LOG_EVENT_SQL = (
    'INSERT INTO "events" ("tick","phase","kind","subject_type","subject_id",'
    '"importance","payload_json","created_at") VALUES (?,?,?,?,?,?,?,?)'
)


class Store:
    def __init__(self, path: str, *, create: bool = True, read_only: bool = False,
                 existing_only: bool = False):
        self.path = path
        self.read_only = bool(read_only)
        self._compress_payloads = False
        self._closed = False
        self._event_phase_override: Optional[str] = None
        self._savepoint_depth = 0
        self._rollback_generation = 0
        self._memories_write_gen = 0
        self._firms_write_gen = 0
        self._lock = threading.RLock()
        self._insert_sql_cache: dict[tuple[str, tuple[str, ...]], str] = {}
        self._update_sql_cache: dict[tuple[str, tuple[str, ...]], str] = {}
        if existing_only:
            if read_only:
                raise ValueError("existing_only and read_only are mutually exclusive")
            from .existing import open_existing, validate_schema
            def validate(conn):
                row = conn.execute("SELECT schema_version FROM run_meta WHERE id=1").fetchone()
                if row is None or row[0] != SCHEMA_VERSION:
                    raise ValueError("existing run requires the current schema; migration is forbidden")
                validate_schema(conn, initialize_schema)
            self.conn = open_existing(path, validate)
            return
        if self.read_only:
            self.conn = open_read_only_connection(path)
            return
        if create:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        configure_payload_reads(self.conn)
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA recursive_triggers = ON")
        self.conn.execute("PRAGMA busy_timeout = 5000")
        try:
            # Compatibility is checked inside initialize_schema before its
            # first write. Close this constructor-owned handle if it fails.
            initialize_schema(self.conn)
        except Exception:
            self.conn.close()
            raise
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA synchronous = NORMAL")
        self.conn.execute("PRAGMA wal_autocheckpoint = 20000")
        self.conn.execute("PRAGMA cache_size = -64000")
        self.conn.execute("PRAGMA temp_store = MEMORY")
        self.conn.execute("PRAGMA mmap_size = 268435456")
        # Use native C sqlite3.Row when no compressed BLOB payloads exist;
        # setting store.compress_payloads = True re-enables payload_row_factory.
        has_blob = self.conn.execute(
            "SELECT 1 FROM llm_calls WHERE typeof(request_json)='blob' "
            "OR typeof(response_json)='blob' LIMIT 1"
        ).fetchone()
        if has_blob is None:
            self.conn.row_factory = sqlite3.Row

    @property
    def compress_payloads(self) -> bool:
        return bool(getattr(self, "_compress_payloads", False))

    @compress_payloads.setter
    def compress_payloads(self, value: bool) -> None:
        enabled = bool(value)
        self._compress_payloads = enabled
        conn = getattr(self, "conn", None)
        if enabled and conn is not None:
            configure_payload_reads(conn)

    @classmethod
    def from_read_only_connection(
            cls, path: str | Path, connection: sqlite3.Connection) -> "Store":
        """Adopt an existing query-only SQLite connection as a Store."""
        query_only = connection.execute("PRAGMA query_only").fetchone()
        if query_only is None or query_only[0] != 1:
            raise ValueError("connection must have PRAGMA query_only enabled")
        configure_payload_reads(connection)
        assert_schema_compatible(connection)
        store = cls.__new__(cls)
        store.path = str(Path(path).resolve())
        store.read_only = True
        store._compress_payloads = False
        store._closed = False
        store._event_phase_override = None
        store._savepoint_depth = 0
        store._rollback_generation = 0
        store._memories_write_gen = 0
        store._firms_write_gen = 0
        store._lock = threading.RLock()
        store._insert_sql_cache = {}
        store._update_sql_cache = {}
        store.conn = connection
        return store

    def _op_lock(self) -> threading.RLock:
        lock = getattr(self, "_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._lock = lock
        return lock

    @contextmanager
    def transaction_lock(self):
        """Serialize multi-statement operations sharing this SQLite connection across threads."""
        with self._op_lock():
            yield

    def _note_sql_write(self, sql: str) -> None:
        stripped = sql.lstrip()
        if not stripped:
            return
        ch = stripped[0]
        if ch not in ("U", "u", "D", "d"):
            return
        low = stripped.lower()
        if "firms" in low and (low.startswith("update ") or low.startswith("delete ")):
            self._firms_write_gen = getattr(self, "_firms_write_gen", 0) + 1
        elif "memories" in low and (low.startswith("update ") or low.startswith("delete ")):
            if "last_accessed_tick" not in low and "set demoted=1" not in low:
                self._memories_write_gen = getattr(self, "_memories_write_gen", 0) + 1

    # ── raw helpers ──────────────────────────────────────────────────────────
    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._op_lock():
            cur = self.conn.execute(sql, tuple(params))
            self._note_sql_write(sql)
            return cur

    def executemany(self, sql: str, seq: Iterable[Iterable[Any]]) -> sqlite3.Cursor:
        with self._op_lock():
            cur = self.conn.executemany(sql, [tuple(p) for p in seq])
            self._note_sql_write(sql)
            return cur

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._op_lock():
            return self.conn.execute(sql, tuple(params)).fetchall()

    def query_tuples(self, sql: str, params: Iterable[Any] = ()) -> list[tuple]:
        """Execute a read query returning raw tuples (bypassing payload_row_factory).

        Only use for non-payload tables (such as accounts, beliefs, shares, memories)
        where allocating sqlite3.Row wrappers is unnecessary overhead.
        """
        with self._op_lock():
            cur = self.conn.cursor()
            cur.row_factory = None
            try:
                return cur.execute(sql, tuple(params)).fetchall()
            finally:
                cur.close()

    def query_one(self, sql: str, params: Iterable[Any] = ()) -> Optional[sqlite3.Row]:
        with self._op_lock():
            return self.conn.execute(sql, tuple(params)).fetchone()

    def scalar(self, sql: str, params: Iterable[Any] = (), default=None):
        row = self.query_one(sql, params)
        if row is None:
            return default
        val = row[0]
        return default if val is None else val

    def insert(self, table: str, **cols) -> int:
        if self.compress_payloads and table == "llm_calls":
            cols = {key: pack_payload(value)
                    if key in {"request_json", "response_json"} else value
                    for key, value in cols.items()}
        keys = tuple(cols.keys())
        cache = getattr(self, "_insert_sql_cache", None)
        cache_key = (table, keys)
        sql = cache.get(cache_key) if cache is not None else None
        if sql is None:
            placeholders = ",".join("?" for _ in keys)
            quoted_keys = ",".join(_quote_identifier(k) for k in keys)
            sql = (f"INSERT INTO {_quote_identifier(table)} "
                   f"({quoted_keys}) VALUES ({placeholders})")
            if cache is not None:
                cache[cache_key] = sql
        with self._op_lock():
            cur = self.conn.execute(sql, tuple(cols.values()))
            return int(cur.lastrowid)

    def update(self, table: str, id_val: int, **cols) -> None:
        if not cols:
            return
        keys = tuple(cols.keys())
        cache = getattr(self, "_update_sql_cache", None)
        cache_key = (table, keys)
        sql = cache.get(cache_key) if cache is not None else None
        if sql is None:
            assigns = ",".join(f"{_quote_identifier(k)}=?" for k in keys)
            sql = f"UPDATE {_quote_identifier(table)} SET {assigns} WHERE id=?"
            if cache is not None:
                cache[cache_key] = sql
        params = (*cols.values(), id_val)
        with self._op_lock():
            self.conn.execute(sql, params)
            if table == "firms":
                self._firms_write_gen = getattr(self, "_firms_write_gen", 0) + 1
            elif table == "memories" and (len(cols) != 1 or "last_accessed_tick" not in cols):
                self._memories_write_gen = getattr(self, "_memories_write_gen", 0) + 1

    def commit(self) -> None:
        with self._op_lock():
            if getattr(self, "_savepoint_depth", 0) > 0:
                # Never shatter an enclosing SQLite SAVEPOINT from nested helpers;
                # the outermost savepoint commits atomically on RELEASE.
                return
            self.conn.commit()

    @contextmanager
    def savepoint(self, name: str):
        safe = name if name.isidentifier() else "".join(ch for ch in name if ch.isalnum() or ch == "_")
        if not safe:
            raise ValueError("savepoint name must contain an alphanumeric character")
        with self._op_lock():
            self.conn.execute(f"SAVEPOINT {safe}")
            self._savepoint_depth = getattr(self, "_savepoint_depth", 0) + 1
            try:
                yield
            except BaseException:
                self._savepoint_depth = max(0, self._savepoint_depth - 1)
                self._rollback_generation += 1
                self.conn.execute(f"ROLLBACK TO {safe}")
                self.conn.execute(f"RELEASE {safe}")
                raise
            else:
                self._savepoint_depth = max(0, self._savepoint_depth - 1)
                self.conn.execute(f"RELEASE {safe}")

    def begin_write_batch(self, name: str) -> str:
        """Open a SQLite SAVEPOINT without holding the Python lock across awaits.

        Use only from the single-flight World loop when serializing phases that
        also submit synchronous work to the dedicated writer thread.
        """
        safe = "".join(ch for ch in name if ch.isalnum() or ch == "_")
        if not safe:
            raise ValueError("batch name must contain an alphanumeric character")
        with self._op_lock():
            if not self.conn.in_transaction:
                self._batch_start_tick = self.tick
            self.conn.execute(f"SAVEPOINT {safe}")
            self._savepoint_depth = getattr(self, "_savepoint_depth", 0) + 1
        return safe

    def end_write_batch(self, safe_name: str, *, rollback: bool = False) -> None:
        """Release (or roll back and release) a write batch opened by ``begin_write_batch``."""
        with self._op_lock():
            self._savepoint_depth = max(0, getattr(self, "_savepoint_depth", 0) - 1)
            if rollback:
                self._rollback_generation += 1
                self.conn.execute(f"ROLLBACK TO {safe_name}")
            self.conn.execute(f"RELEASE {safe_name}")
            if not self.conn.in_transaction:
                self._batch_start_tick = None

    def close(self) -> None:
        with self._op_lock():
            if self._closed:
                return
            self._closed = True
            try:
                if not self.read_only:
                    self.conn.commit()
            finally:
                self.conn.close()

    # ── run metadata ─────────────────────────────────────────────────────────
    def init_run_meta(self, run_id: str, seed: int, config: dict,
                      parent_run_id: Optional[str] = None, fork_tick: Optional[int] = None) -> None:
        with self._op_lock():
            existing = self.query_one("SELECT id FROM run_meta WHERE id=1")
            now = _utcnow()
            if existing:
                self.conn.execute(
                    "UPDATE run_meta SET run_id=?, seed=?, config_json=?, updated_at=? WHERE id=1",
                    (run_id, seed, json.dumps(config), now),
                )
            else:
                self.conn.execute(
                    "INSERT INTO run_meta (id, run_id, seed, schema_version, config_json, status, "
                    "tick, created_at, updated_at, parent_run_id, fork_tick) "
                    "VALUES (1,?,?,?,?, 'created', 0, ?, ?, ?, ?)",
                    (run_id, seed, SCHEMA_VERSION, json.dumps(config), now, now, parent_run_id, fork_tick),
                )
            self.commit()

    def get_meta(self) -> sqlite3.Row:
        return self.query_one("SELECT * FROM run_meta WHERE id=1")

    def set_meta(self, **cols) -> None:
        cols["updated_at"] = _utcnow()
        assigns = ",".join(f"{_quote_identifier(k)}=?" for k in cols)
        with self._op_lock():
            self.conn.execute(
                f"UPDATE {_quote_identifier('run_meta')} SET {assigns} WHERE id=1",
                tuple(cols.values()))

    @property
    def tick(self) -> int:
        return int(self.scalar("SELECT tick FROM run_meta WHERE id=1", default=0))

    @property
    def committed_tick(self) -> int:
        """Observer boundary during an outer day batch spanning awaits."""
        with self._op_lock():
            start = getattr(self, "_batch_start_tick", None)
            if self.conn.in_transaction and start is not None:
                return int(start)
            return self.tick

    @property
    def active_tick(self) -> Optional[int]:
        value = self.scalar("SELECT active_tick FROM run_meta WHERE id=1", default=None)
        return int(value) if value is not None else None

    @property
    def next_phase(self) -> str:
        return str(self.scalar(
            "SELECT next_phase FROM run_meta WHERE id=1", default="NIGHT_CLOSE"))

    # ── events: the append-only spine ────────────────────────────────────────
    @contextmanager
    def event_phase_override(self, phase: Optional[str]):
        """Temporarily rewrite default NIGHT_CLOSE event phases at INSERT time.

        Keeps the ``events`` table strictly append-only when action-triggered
        hooks (such as Semantics-20 estate receipts) invoke helpers whose
        default phase is ``NIGHT_CLOSE``.
        """
        previous = getattr(self, "_event_phase_override", None)
        self._event_phase_override = phase
        try:
            yield
        finally:
            self._event_phase_override = previous

    def log_event(self, tick: int, kind: str, payload: dict | None = None, *,
                  phase: str | None = None, subject_type: str | None = None,
                  subject_id: int | None = None, importance: float = 1.0) -> int:
        override = getattr(self, "_event_phase_override", None)
        effective_phase = override if (override is not None and phase == "NIGHT_CLOSE") else phase
        payload_json = json.dumps(payload) if payload else "{}"
        with self._op_lock():
            cur = self.conn.execute(
                _LOG_EVENT_SQL,
                (
                    tick, effective_phase, kind, subject_type, subject_id,
                    importance, payload_json, _utcnow(),
                ),
            )
            return int(cur.lastrowid)

    def log_events_many(self, rows: Iterable[tuple]) -> None:
        """Bulk-insert event tuples `(tick, phase, kind, subject_type, subject_id, importance, payload_json, created_at)`."""
        seq = list(rows)
        if not seq:
            return
        with self._op_lock():
            self.conn.executemany(_LOG_EVENT_SQL, seq)

    def events_for_tick(self, tick: int) -> list[sqlite3.Row]:
        return self.query("SELECT * FROM events WHERE tick=? ORDER BY id", (tick,))

    def recent_events(self, limit: int = 50, min_importance: float = 0.0) -> list[sqlite3.Row]:
        return self.query(
            "SELECT * FROM events WHERE importance >= ? ORDER BY id DESC LIMIT ?",
            (min_importance, limit),
        )

    # ── metrics ──────────────────────────────────────────────────────────────
    def record_metric(self, tick: int, name: str, value: float) -> None:
        self.insert("metrics", tick=tick, name=name, value=float(value))

    def metric_latest(self, name: str, default: float = 0.0) -> float:
        # id DESC tie-break: several writes can land on the same tick (e.g. the
        # night snapshot re-records policy_rate before EXECUTION moves it); the
        # newest row must win on every SQLite build, not just by plan accident.
        v = self.scalar(
            "SELECT value FROM metrics WHERE name=? ORDER BY tick DESC, id DESC LIMIT 1", (name,)
        )
        return float(v) if v is not None else default

    def metric_series(self, name: str) -> list[tuple[int, float]]:
        rows = self.query("SELECT tick, value FROM metrics WHERE name=? ORDER BY tick", (name,))
        return [(int(r["tick"]), float(r["value"])) for r in rows]

    def metric_at_or_before(self, name: str, tick: int, default: float = 0.0) -> float:
        v = self.scalar(
            "SELECT value FROM metrics WHERE name=? AND tick<=? ORDER BY tick DESC, id DESC LIMIT 1",
            (name, tick),
        )
        return float(v) if v is not None else default


def load_json(value, default=None):
    if value is None or value == "":
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return default
