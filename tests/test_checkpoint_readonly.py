"""Scientific readers never create scratch or writer locks in source archives."""
import hashlib
import stat
from pathlib import Path

import pytest

from engine.checkpoint_formats import checkpoint_database
from engine.incremental_checkpoint import read_incremental, save_incremental
from tests.test_incremental_checkpoint import world


def _manifest(tree):
    return {str(p.relative_to(tree)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in tree.rglob('*') if p.is_file()}


@pytest.mark.parametrize('external_scratch', [False, True])
@pytest.mark.parametrize('lock_present', [False, True])
def test_materialization_preserves_readonly_archive(world, tmp_path, monkeypatch,
                                                   external_scratch, lock_present):
    import tempfile
    tree = tmp_path / 'scientific-source'
    tree.mkdir()
    descriptor = tree / 'checkpoint.icp.json'
    save_incremental(world.store.path, descriptor)
    if not lock_present:
        (tree / '.checkpoint-v2/.lock').unlink()
    scratch = tmp_path / 'private-scratch'
    scratch.mkdir()
    monkeypatch.setattr(tempfile, 'tempdir', str(scratch))
    before = _manifest(tree)
    modes = {p: stat.S_IMODE(p.stat().st_mode) for p in [tree, *tree.rglob('*')]}
    try:
        for p in modes:
            p.chmod(0o555 if p.is_dir() else 0o444)
        options = {'scratch_dir': scratch} if external_scratch else {}
        with checkpoint_database(descriptor, **options) as materialized:
            assert materialized.is_relative_to(scratch)
            assert materialized.is_file()
            assert _manifest(tree) == before
        assert _manifest(tree) == before
        assert not list(scratch.iterdir())
    finally:
        for p, mode in modes.items():
            p.chmod(mode)


def test_concurrent_pruning_rejects_reader_without_publishing(world, tmp_path, monkeypatch):
    import engine.incremental_checkpoint as module
    descriptor = tmp_path / 'checkpoint.icp.json'
    save_incremental(world.store.path, descriptor)
    _, chunks, archive, _ = read_incremental(descriptor)
    original = module._verify_root_objects
    def prune_after_verification(*args, **kwargs):
        original(*args, **kwargs)
        (archive / (chunks[0][1] + '.pack')).unlink()
    monkeypatch.setattr(module, '_verify_root_objects', prune_after_verification)
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    with pytest.raises((OSError, ValueError)):
        with checkpoint_database(descriptor, scratch_dir=scratch):
            pytest.fail('a pruned checkpoint must not be published')
    assert not list(scratch.iterdir())


def test_materialization_resolves_aliased_scratch_for_admission(world, tmp_path, monkeypatch):
    import tempfile
    from research.checkpoint_origins import inspect_checkpoint
    source = tmp_path / 'checkpoint.icp.json'
    world._save_prng_state()
    world.store.set_meta(status='paused', active_tick=None, next_phase='NIGHT_CLOSE', phase_state_json='{}')
    world.store.commit()
    save_incremental(world.store.path, source)
    actual = tmp_path / 'actual-scratch'
    actual.mkdir()
    alias = tmp_path / 'aliased-scratch'
    try:
        alias.symlink_to(actual, target_is_directory=True)
    except OSError:
        pytest.skip('directory symlink privileges unavailable')
    monkeypatch.setattr(tempfile, 'tempdir', str(alias))
    with checkpoint_database(source, scratch_dir=alias) as materialized:
        assert materialized == materialized.resolve()
        assert materialized.is_relative_to(actual)
    inspect_checkpoint(source, max_bytes=16 * 1024**2)
    assert not list(actual.iterdir())


def test_materialization_rejects_scratch_inside_source_archive(world, tmp_path, monkeypatch):
    import tempfile
    tree = tmp_path / 'scientific-source'
    tree.mkdir()
    descriptor = tree / 'checkpoint.icp.json'
    save_incremental(world.store.path, descriptor)
    archive_dir = tree / '.checkpoint-v2'
    before = sorted(p.relative_to(tree) for p in tree.rglob('*'))

    for bad_scratch in (tree, archive_dir):
        with pytest.raises(ValueError, match='outside the source archive'):
            with checkpoint_database(descriptor, scratch_dir=bad_scratch):
                pytest.fail('reader must not create scratch inside source archive')

    monkeypatch.setattr(tempfile, 'tempdir', str(tree))
    with pytest.raises(ValueError, match='outside the source archive'):
        with checkpoint_database(descriptor):
            pytest.fail('default tempdir pointing to source archive must be rejected')

    assert sorted(p.relative_to(tree) for p in tree.rglob('*')) == before


def test_materialization_rejects_unexpected_root_digest(world, tmp_path):
    from engine.incremental_checkpoint import IncrementalCheckpointError
    tree = tmp_path / 'source-digest'
    tree.mkdir()
    descriptor = tree / 'checkpoint.icp.json'
    receipt = save_incremental(world.store.path, descriptor)
    scratch = tmp_path / 'digest-scratch'
    scratch.mkdir()
    with checkpoint_database(
        descriptor, scratch_dir=scratch, expected_root_sha256=receipt['root_sha256']
    ) as materialized:
        assert materialized.is_file()
    with pytest.raises(IncrementalCheckpointError, match='root digest mismatch'):
        with checkpoint_database(
            descriptor, scratch_dir=scratch, expected_root_sha256='0' * 64
        ):
            pytest.fail('mismatched root digest must not materialize')
    assert not list(scratch.iterdir())
