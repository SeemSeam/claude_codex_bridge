"""The OMP worker rig's isolation gate decides from mountinfo text and the environment alone; nothing here starts a smoke."""
from __future__ import annotations

import os
from pathlib import Path

from omp_worker_fixture import TMPFS_SOURCE, Fixture, command, kept_location, private_mounts


def mountinfo(*mounts):
    """``/proc/self/mountinfo`` lines for ``(mountpoint, type, source, propagation)`` mounts, as the kernel writes them."""
    return '\n'.join(f'{30 + index} 1 0:{index} / {point} rw {propagation}- {kind} {source} rw'
                     for index, (point, kind, source, propagation) in enumerate(mounts))


def test_private_tmpfs_without_any_propagation_is_the_only_accepted_namespace():
    assert private_mounts(mountinfo(('/', 'ext4', '/dev/sda2', ''), ('/tmp', 'tmpfs', TMPFS_SOURCE, '')))
    for name, refused in (
            ('propagation left shared', mountinfo(('/', 'ext4', '/dev/sda2', 'shared:1 '), ('/tmp', 'tmpfs', TMPFS_SOURCE, ''))),
            ('receiving the host mounts', mountinfo(('/', 'ext4', '/dev/sda2', 'master:3 '), ('/tmp', 'tmpfs', TMPFS_SOURCE, ''))),
            ('a tmpfs the host shares', mountinfo(('/', 'ext4', '/dev/sda2', ''), ('/tmp', 'tmpfs', 'tmpfs', ''))),
            ('no private /tmp', mountinfo(('/', 'ext4', '/dev/sda2', ''))),
            ('unreadable mountinfo', '')):
        assert not private_mounts(refused), name


def test_command_mounts_the_private_tmpfs_before_the_smoke_runs():
    text = command('test/x.py')
    assert text.index('mount -t tmpfs') < text.index('exec env -i') < text.index('.venv/bin/python test/x.py')
    assert '--propagation private' in text and f'{TMPFS_SOURCE} /tmp' in text


def test_environment_binds_the_daemon_to_the_private_socket_alone(tmp_path, monkeypatch):
    for key, value in dict(TMUX='/tmp/other,1,0', TMUX_PANE='%7', CCB_TMUX_SOCKET='default',
                           CCB_TMUX_CONFIG='/etc/tmux.conf').items():
        monkeypatch.setenv(key, value)
    fixture = Fixture(tmp_path, None)
    fixture.environment()
    assert not {'TMUX', 'TMUX_PANE', 'CCB_TMUX_SOCKET'} & set(os.environ)
    assert os.environ['CCB_TMUX_SOCKET_PATH'] == fixture.sock == str(tmp_path / 'test.sock')
    assert os.environ['TMUX_TMPDIR'] == os.environ['TMPDIR'] == str(tmp_path)
    assert fixture.base == ['tmux', '-f', '/dev/null', '-S', fixture.sock] and os.environ['CCB_TMUX_CONFIG'] == '/dev/null'


def test_a_kept_project_survives_only_in_a_host_directory_outside_the_private_tmp(monkeypatch):
    root = Path('/tmp/w-kept00000')
    monkeypatch.delenv('CCB_FIXTURE_KEEP', raising=False)
    assert kept_location(root) is None  # nothing named: the project ends with its namespace
    for named in ('/tmp', '/tmp/host-elsewhere', '/ccb-fixture-keep-test'):
        monkeypatch.setenv('CCB_FIXTURE_KEEP', named)
        assert kept_location(root) is None, named  # under /tmp, or a host directory that is not writable
    monkeypatch.setattr(os, 'access', lambda path, mode: True)  # scoped: the one predicate that consults the host
    assert kept_location(root) == Path('/ccb-fixture-keep-test/w-kept00000')


def test_diagnostics_report_a_dead_pane_instead_of_raising():
    def gone():
        raise RuntimeError('pane %0 is gone')

    assert Fixture.safe(gone) == '<RuntimeError>' and Fixture.safe(len, 'abc') == 3
