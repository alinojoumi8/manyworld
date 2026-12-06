"""A bounded logical SQLite image captured while its writer is excluded.

This is a storage image, not a new scientific canonicalization. WAL-index and
WAL layout follow https://sqlite.org/walformat.html. Callers must retain this
context until all reads and SQLite evidence collection have completed.
"""
from __future__ import annotations

import os
import multiprocessing
import sqlite3
import struct
from contextlib import ExitStack, contextmanager
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from engine.storage_policy import _is_link


class CheckpointImageError(ValueError):
    """The source cannot be captured with a bounded, stable logical image."""


LOCK_BYTE_OFFSET = 1 << 30  # Reserved 1 GiB SQLite pending/lock-byte page.


def _checksum(data: bytes, endian: str, seed: tuple[int, int] = (0, 0)) -> tuple[int, int]:
    if len(data) % 8:
        raise CheckpointImageError("invalid checksum input")
    words = struct.unpack(endian + str(len(data) // 4) + "I", data)
    a, b = seed
    for i in range(0, len(words), 2):
        a = (a + words[i] + b) & 0xFFFFFFFF
        b = (b + words[i + 1] + a) & 0xFFFFFFFF
    return a, b


def _read_at(handle, offset: int, size: int) -> bytes:
    handle.seek(offset)
    data = handle.read(size)
    if len(data) != size:
        raise CheckpointImageError("truncated SQLite image")
    return data


def _open_regular(stack: ExitStack, path: Path):
    if _is_link(path) or not path.is_file() or path.stat().st_nlink != 1:
        raise CheckpointImageError("SQLite image must be a regular file")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    handle = os.fdopen(fd, "rb", buffering=1024 * 1024)
    stack.callback(handle.close)
    return handle


class LogicalImage:
    """Sequential chunk reader over main bytes and committed WAL page images."""

    def __init__(self, main, wal, page_size, page_count, frames, *, source=None):
        self.source = source
        self._overlay_size = None
        self._overlays = None
        self.main = main
        self.wal = wal
        self.page_size = page_size
        self.size = page_size * page_count
        self.frames = frames
        self.main_size = os.fstat(main.fileno()).st_size

    def chunks(self, chunk_size: int = 1024 * 1024, *, start=0, stop=None):
        if chunk_size < self.page_size or chunk_size % self.page_size:
            raise ValueError("chunk size must be page aligned")
        count = (self.size + chunk_size - 1) // chunk_size
        stop = count if stop is None else stop
        if (type(start) is not int or type(stop) is not int
                or not 0 <= start <= stop <= count):
            raise ValueError("invalid logical chunk range")
        if self._overlay_size != chunk_size:
            overlays = {}
            for page, frame in self.frames.items():
                offset = (page - 1) * self.page_size
                overlays.setdefault(offset // chunk_size, []).append((offset, frame))
            self._overlays, self._overlay_size = overlays, chunk_size
        overlays = self._overlays
        for index in range(start, stop):
            offset = index * chunk_size
            length = min(chunk_size, self.size - offset)
            available = min(length, max(0, self.main_size - offset))
            data = _read_at(self.main, offset, available)
            changes = overlays.get(offset // chunk_size, ())
            if not changes and available == length:
                yield data
                continue
            data = bytearray(data)
            data.extend(b"\0" * (length - available))
            covered = set()
            for absolute, frame in changes:
                start = absolute - offset
                data[start:start + self.page_size] = _read_at(
                    self.wal, frame, self.page_size)
                covered.add(start)
            for start in range(available, length, self.page_size):
                if start not in covered and offset + start != LOCK_BYTE_OFFSET:
                    raise CheckpointImageError("missing logical page")
            yield bytes(data)


# Raw descriptors must live outside every process holding SQLite connections.
# POSIX close() on any descriptor cancels that process's locks on the inode,
# including SQLite's database and WAL-index locks. A later reader may then
# truncate a still-mapped WAL index and crash the writer with SIGBUS.
_RAW_CAPTURE = None


def _open_capture(source: str, page_size: int, page_count: int, max_wal_frames: int) -> dict:
    global _RAW_CAPTURE
    database = Path(source)
    stack = ExitStack()
    try:
        main = _open_regular(stack, database)
        header = _read_at(main, 0, 100)
        if header[:16] != b"SQLite format 3\0":
            raise CheckpointImageError("invalid SQLite header")
        wal_path = Path(str(database) + "-wal")
        shm_path = Path(str(database) + "-shm")
        frames = {}
        wal = None
        shm = None
        index = None
        if wal_path.exists() and wal_path.stat().st_size:
            wal = _open_regular(stack, wal_path)
            shm = _open_regular(stack, shm_path)
            # The writer lock makes SQLite's two native-endian header copies
            # stable. Never infer committed length from the physical WAL size.
            index = _read_at(shm, 0, 96)
            first = index[:48]
            if first != index[48:] or first[12] != 1:
                raise CheckpointImageError("inconsistent WAL index")
            if struct.unpack("=I", first[:4])[0] != 3007000:
                raise CheckpointImageError("unsupported WAL index version")
            if _checksum(first[:40], "=") != struct.unpack("=II", first[40:]):
                raise CheckpointImageError("invalid WAL index checksum")
            nframes, npages = struct.unpack("=II", first[16:24])
            indexed_size = struct.unpack("=H", first[14:16])[0]
            indexed_size = 65536 if indexed_size == 1 else indexed_size
            if nframes > max_wal_frames:
                raise CheckpointImageError("WAL frame limit exceeded")
            if nframes:
                wh = _read_at(wal, 0, 32)
                magic, version, wal_page_size = struct.unpack(">III", wh[:12])
                if magic not in (0x377F0682, 0x377F0683) or version != 3007000:
                    raise CheckpointImageError("unsupported WAL format")
                if wal_page_size != page_size or indexed_size != page_size:
                    raise CheckpointImageError("inconsistent WAL page size")
                if npages != page_count or wh[16:24] != first[32:40]:
                    raise CheckpointImageError("inconsistent WAL generation")
                endian = ">" if magic & 1 else "<"
                rolling = _checksum(wh[:24], endian)
                if rolling != struct.unpack(">II", wh[24:]):
                    raise CheckpointImageError("invalid WAL header checksum")
                for i in range(nframes):
                    pos = 32 + i * (24 + page_size)
                    fh = _read_at(wal, pos, 24)
                    page, committed_pages = struct.unpack(">II", fh[:8])
                    if page < 1 or fh[8:16] != wh[16:24]:
                        raise CheckpointImageError("invalid WAL frame")
                    payload = _read_at(wal, pos + 24, page_size)
                    rolling = _checksum(fh[:8], endian, rolling)
                    rolling = _checksum(payload, endian, rolling)
                    checksums = struct.unpack(">II", fh[16:24])
                    if rolling != checksums:
                        raise CheckpointImageError("invalid WAL frame checksum")
                    if page <= page_count:
                        frames[page] = pos + 24
                    if i == nframes - 1:
                        if committed_pages != page_count or checksums != struct.unpack(
                                "=II", first[24:32]):
                            raise CheckpointImageError("invalid WAL commit boundary")
        image = LogicalImage(main, wal, page_size, page_count, frames, source=database)
        _RAW_CAPTURE = stack, image, shm, index
        def identity(handle):
            stat = os.fstat(handle.fileno())
            return stat.st_dev, stat.st_ino
        return {"source": source, "main": identity(main),
                "wal": identity(wal) if wal else None,
                "page_size": page_size, "page_count": page_count,
                "frames": frames}
    except BaseException:
        stack.close()
        raise


def _capture_chunks(chunk_size: int, start: int, stop: int) -> list[bytes]:
    return list(_RAW_CAPTURE[1].chunks(chunk_size, start=start, stop=stop))


def _finish_capture() -> None:
    global _RAW_CAPTURE
    stack, _, shm, index = _RAW_CAPTURE
    try:
        if index is not None:
            # Bypass the buffered header cached during initial validation.
            os.lseek(shm.fileno(), 0, os.SEEK_SET)
            if os.read(shm.fileno(), 96) != index:
                raise CheckpointImageError("WAL changed during capture")
    finally:
        stack.close()
        _RAW_CAPTURE = None


class CapturedImage:
    """Bounded access to raw bytes owned by a SQLite-free spawned reader."""

    def __init__(self, pool, spec):
        self._pool = pool
        self.spec = spec
        self.source = Path(spec["source"])
        self.page_size = spec["page_size"]
        self.size = self.page_size * spec["page_count"]
        self.frames = spec["frames"]

    def chunks(self, chunk_size=1024 * 1024, *, start=0, stop=None):
        if chunk_size < self.page_size or chunk_size % self.page_size:
            raise ValueError("chunk size must be page aligned")
        count = (self.size + chunk_size - 1) // chunk_size
        stop = count if stop is None else stop
        if (type(start) is not int or type(stop) is not int
                or not 0 <= start <= stop <= count):
            raise ValueError("invalid logical chunk range")
        batch = max(1, (8 * 1024 * 1024) // chunk_size)
        for offset in range(start, stop, batch):
            yield from self._pool.submit(
                _capture_chunks, chunk_size, offset, min(offset + batch, stop)).result()


@contextmanager
def logical_image(path: str | Path, *, max_bytes: int = 64 * 1024**3,
                  max_wal_frames: int = 262144):
    """Exclude writers and capture the committed image without losing locks.

    SQLite evidence and writer exclusion belong to this process; raw database,
    WAL and WAL-index handles belong only to a spawned SQLite-free process.
    All readers finish and close before writer exclusion is released.
    """
    database = Path(path).absolute()
    if database.is_symlink() or not database.is_file():
        raise CheckpointImageError("source database must already exist")
    if any(_is_link(p) for p in (database, *database.parents)):
        raise CheckpointImageError("source database may not be aliased")
    with ExitStack() as stack:
        db = sqlite3.connect(database.as_uri() + "?mode=rw", uri=True,
                             timeout=0, isolation_level=None)
        stack.callback(db.close)
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        stack.callback(db.rollback)
        db.execute("PRAGMA query_only=ON")
        page_size = int(db.execute("PRAGMA page_size").fetchone()[0])
        page_count = int(db.execute("PRAGMA page_count").fetchone()[0])
        if page_size not in (512, 1024, 2048, 4096, 8192, 16384, 32768, 65536):
            raise CheckpointImageError("unsupported SQLite page size")
        if page_count < 1 or page_count * page_size > max_bytes:
            raise CheckpointImageError("SQLite image size exceeds limit")
        pool = stack.enter_context(ProcessPoolExecutor(
            max_workers=1, mp_context=multiprocessing.get_context("spawn")))
        spec = pool.submit(_open_capture, str(database), page_size, page_count,
                           max_wal_frames).result()
        try:
            yield db, CapturedImage(pool, spec)
        finally:
            pool.submit(_finish_capture).result()
