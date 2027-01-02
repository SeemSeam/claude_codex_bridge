import fcntl
import os
from pathlib import Path
import pytest
from ccbd import legacy_codex_owner as owner
from provider_backends.residency.native_pane import NativeConflict


@pytest.mark.parametrize('file', ['.coordination.lock', 'test.lock'])
def test_existing_writer_excluded(tmp_path, monkeypatch, file):
    directory = tmp_path / 'thread-writer-locks'
    directory.mkdir()
    for name in ('.coordination.lock', 'test.lock'):
        (directory / name).touch(mode=0o600)
    trusted = owner._trusted
    monkeypatch.setattr(owner, '_trusted', lambda path, info: trusted(path, info) if tmp_path in path.parents else None)
    with (directory / file).open() as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        with pytest.raises(BlockingIOError), owner._writers(tmp_path, 'test'):
            pytest.fail('accepted another writer')
    with owner._writers(tmp_path, 'test'), (directory / file).open() as other:
        with pytest.raises(BlockingIOError):
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_cross_uid_leader_and_orphan(monkeypatch):
    monkeypatch.setattr(os, 'getuid', lambda: 123)
    procs = {1: owner.Process(0, 0, 1, 1, 1, 'init'), 3: owner.Process(123, 1, 3, 1, 120, 'python')}
    owner._sessions(procs, 10, 100)
    del procs[1]
    with pytest.raises(NativeConflict, match='legacy_unknown_session'):
        owner._sessions(procs, 10, 100)
    procs[1] = owner.Process(123, 0, 1, 1, 20, 'codex')
    with pytest.raises(NativeConflict, match='legacy_surviving_session'):
        owner._sessions(procs, 10, 100)
