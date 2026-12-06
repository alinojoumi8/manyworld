"""Explicit storage-version routing; legacy SQLite remains the default."""
from contextlib import contextmanager
from pathlib import Path
import tempfile


def checkpoint_format(config: dict) -> str:
    value = config.get("checkpoint_format", "sqlite-v1")
    if value not in ("sqlite-v1", "incremental-v2"):
        raise ValueError("checkpoint_format must be sqlite-v1 or incremental-v2")
    return value


def checkpoint_path(directory: Path, run_id: str, tick: int, config: dict) -> Path:
    suffix = ".icp.json" if checkpoint_format(config) == "incremental-v2" else ".db"
    path = directory / f"{run_id}_t{tick}{suffix}"
    if path.parent != directory:
        raise ValueError("checkpoint identity escapes its directory")
    return path


def is_incremental(path: str | Path) -> bool:
    return Path(path).name.endswith(".icp.json")


@contextmanager
def checkpoint_database(path: str | Path, *, max_bytes: int = 64 * 1024**3,
                        scratch_dir: str | Path | None = None,
                        expected_root_sha256: str | None = None):
    """Resolve a v2 artifact into a verified private SQLite copy for readers.

    Materialization is intentionally explicit: restore has its own measured
    cost and is never hidden in checkpoint-save timings. Legacy paths pass
    through untouched, so existing historical checks retain their semantics.
    """
    source = Path(path)
    if not is_incremental(source):
        yield source
        return
    from engine.incremental_checkpoint import _restore_incremental
    # Reader scratch belongs outside the scientific source tree. TMPDIR can
    # select a private disk location; callers may also pass one explicitly.
    source_dir = source.resolve().parent
    archive_dir = source_dir / ".checkpoint-v2"
    effective_parent = Path(
        scratch_dir if scratch_dir is not None else tempfile.gettempdir()
    ).resolve()
    if effective_parent == source_dir or effective_parent.is_relative_to(archive_dir):
        raise ValueError("checkpoint reader scratch directory must be outside the source archive")
    with tempfile.TemporaryDirectory(prefix=".manyworld-checkpoint-", dir=effective_parent) as directory:
        target = Path(directory).resolve() / "checkpoint.db"
        # Immutable roots/packs are fully verified without opening a source
        # writer lock. Concurrent pruning may reject this read; every chunk and
        # SQLite proof is checked before any materialized copy is published.
        _restore_incremental(
            source, target, max_bytes=max_bytes,
            expected_root_sha256=expected_root_sha256,
        )
        yield target
