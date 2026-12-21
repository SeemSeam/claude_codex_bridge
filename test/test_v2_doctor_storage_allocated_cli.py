from __future__ import annotations

import json
import os
import subprocess
import sys
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest

import cli.phase2 as phase2_module
from cli.models import ParsedDoctorCommand
from cli.phase2 import maybe_handle_phase2
from cli.phase2_runtime.context import should_bootstrap_if_missing
from cli.phase2_runtime.handlers_ops import handle_doctor
from cli.render import render_doctor_storage_allocated
from cli.services.doctor_storage import sanitize_doctor_storage_error


def _sample_allocated_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        'schema_version': 1,
        'report': 'storage_allocated',
        'observed_at': '2026-12-14T00:00:00Z',
        'scope': 'project',
        'coverage': 'complete',
        'errors_by_reason': {},
        'logical_bytes': 12288,
        'allocated_bytes': 8192,
        'directory_bytes': 4096,
        'shared_bytes': 4096,
        'file_count': 3,
        'by_agent': {
            'agent1': {'logical_bytes': 12288, 'allocated_bytes': 8192, 'file_count': 3},
        },
        'by_class': {
            'session': {'logical_bytes': 12288, 'allocated_bytes': 8192, 'file_count': 3},
        },
        'by_provider': {
            'codex': {'logical_bytes': 12288, 'allocated_bytes': 8192, 'file_count': 3},
        },
    }
    payload.update(overrides)
    return payload


def _snapshot_tree(root: Path) -> set[tuple[str, int | None]]:
    items: set[tuple[str, int | None]] = set()
    for path in sorted(root.rglob('*')):
        rel = path.relative_to(root).as_posix()
        size = path.lstat().st_size if not path.is_dir() else None
        items.add((rel, size))
    return items


def test_phase2_doctor_storage_allocated_bypasses_context_and_bootstrap(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    project_root = tmp_path / 'repo-no-ccb'
    project_root.mkdir()
    seen: list[tuple[Path | None, str | None]] = []

    def forbid(*_args, **_kwargs):
        raise AssertionError('allocated branch must not enter normal context/bootstrap/v1 dispatch')

    monkeypatch.setattr(phase2_module, '_build_context', forbid)
    monkeypatch.setattr(phase2_module, 'ensure_bootstrap_project_config', forbid)
    monkeypatch.setattr(phase2_module, '_dispatch', forbid)
    monkeypatch.setattr(phase2_module, 'doctor_storage_summary', forbid)
    monkeypatch.setattr(
        phase2_module,
        'doctor_storage_allocated',
        lambda *, cwd=None, project=None: (seen.append((cwd, project)), _sample_allocated_payload())[1],
    )

    stdout = StringIO()
    stderr = StringIO()
    code = maybe_handle_phase2(
        ['doctor', 'storage', '--allocated', '--json'],
        cwd=project_root,
        stdout=stdout,
        stderr=stderr,
    )

    assert code == 0
    assert stderr.getvalue() == ''
    assert seen == [(project_root, None)]
    assert json.loads(stdout.getvalue()) == _sample_allocated_payload()
    assert not (project_root / '.ccb').exists()


def test_phase2_doctor_storage_allocated_passes_precommand_project_without_side_effects(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    caller_cwd = tmp_path / 'caller-cwd'
    target_project = tmp_path / 'target-project'
    caller_cwd.mkdir()
    target_project.mkdir()
    seen: list[tuple[Path | None, str | None]] = []

    def forbid(*_args, **_kwargs):
        raise AssertionError('allocated branch must not build normal context or bootstrap config')

    monkeypatch.setattr(phase2_module, '_build_context', forbid)
    monkeypatch.setattr(phase2_module, 'ensure_bootstrap_project_config', forbid)
    monkeypatch.setattr(
        phase2_module,
        'doctor_storage_allocated',
        lambda *, cwd=None, project=None: (seen.append((cwd, project)), _sample_allocated_payload())[1],
    )

    stdout = StringIO()
    stderr = StringIO()
    code = maybe_handle_phase2(
        ['--project', str(target_project), 'doctor', 'storage', '--allocated'],
        cwd=caller_cwd,
        stdout=stdout,
        stderr=stderr,
    )

    assert code == 0
    assert stderr.getvalue() == ''
    assert seen == [(caller_cwd, str(target_project))]
    output = stdout.getvalue()
    assert 'storage_report: storage_allocated' in output
    assert 'storage_coverage: complete' in output
    assert 'storage_logical_bytes: 12288' in output
    assert 'storage_allocated_bytes: 8192' in output
    assert 'storage_directory_bytes: 4096' in output
    assert 'storage_shared_bytes: 4096' in output
    assert 'storage_file_count: 3' in output
    assert 'storage_class: class=session logical_bytes=12288 allocated_bytes=8192 file_count=3' in output
    assert 'storage_provider: provider=codex logical_bytes=12288 allocated_bytes=8192 file_count=3' in output
    assert 'storage_agent: agent=agent1 logical_bytes=12288 allocated_bytes=8192 file_count=3' in output
    assert str(target_project) not in output
    assert str(caller_cwd) not in output
    assert not (caller_cwd / '.ccb').exists()
    assert not (target_project / '.ccb').exists()


def test_render_doctor_storage_allocated_keeps_null_as_unknown_and_lists_errors() -> None:
    partial_lines = render_doctor_storage_allocated(
        _sample_allocated_payload(
            coverage='partial',
            logical_bytes=1024,
            allocated_bytes=None,
            directory_bytes=None,
            shared_bytes=None,
            file_count=2,
            errors_by_reason={'vanished': 1, 'permission_denied': 2},
            by_agent={'agent1': {'logical_bytes': 1024, 'allocated_bytes': None, 'file_count': 2}},
            by_class={},
            by_provider={},
        )
    )
    assert 'storage_coverage: partial' in partial_lines
    assert 'storage_logical_bytes: 1024' in partial_lines
    assert 'storage_allocated_bytes: unknown' in partial_lines
    assert 'storage_directory_bytes: unknown' in partial_lines
    assert 'storage_shared_bytes: unknown' in partial_lines
    assert 'storage_error: reason=permission_denied count=2' in partial_lines
    assert 'storage_error: reason=vanished count=1' in partial_lines
    assert 'storage_agent: agent=agent1 logical_bytes=1024 allocated_bytes=unknown file_count=2' in partial_lines

    unsupported_lines = render_doctor_storage_allocated(
        _sample_allocated_payload(
            coverage='unsupported',
            logical_bytes=0,
            allocated_bytes=None,
            directory_bytes=None,
            shared_bytes=None,
            file_count=0,
            by_agent={},
            by_class={},
            by_provider={},
        )
    )
    assert 'storage_coverage: unsupported' in unsupported_lines
    assert 'storage_logical_bytes: 0' in unsupported_lines
    assert 'storage_allocated_bytes: unknown' in unsupported_lines


def test_render_doctor_storage_allocated_rebuildable_cache_v1_v2_order_and_inventory_note() -> None:
    for legacy_payload in (
        _sample_allocated_payload(),
        _sample_allocated_payload(rebuildable_cache=[]),
    ):
        legacy_lines = render_doctor_storage_allocated(legacy_payload)
        assert not any(line.startswith('storage_rebuildable_cache') for line in legacy_lines)

    v1_rows = [
        {
            'project': 'project',
            'agent': 'worker',
            'provider': 'claude',
            'logical_bytes': 4096,
            'allocated_bytes': 0,
            'file_count': 1,
        },
        {
            'project': 'project',
            'agent': None,
            'provider': 'codex',
            'logical_bytes': 8192,
            'allocated_bytes': 8192,
            'file_count': 2,
        },
        {
            'project': 'project',
            'agent': 'agent1',
            'provider': None,
            'logical_bytes': 16384,
            'allocated_bytes': 8192,
            'file_count': 4,
        },
    ]
    v1_lines = render_doctor_storage_allocated(_sample_allocated_payload(rebuildable_cache=v1_rows))
    v1_reversed = render_doctor_storage_allocated(
        _sample_allocated_payload(rebuildable_cache=list(reversed(v1_rows)))
    )
    assert v1_lines == v1_reversed
    v1_cache_lines = [line for line in v1_lines if line.startswith('storage_rebuildable_cache')]
    assert v1_cache_lines == [
        'storage_rebuildable_cache_note: inventory only; not an estimate of reclaimable space',
        'storage_rebuildable_cache: project=project agent=agent1 provider=unknown logical_bytes=16384 allocated_bytes=8192 file_count=4',
        'storage_rebuildable_cache: project=project agent=unknown provider=codex logical_bytes=8192 allocated_bytes=8192 file_count=2',
        'storage_rebuildable_cache: project=project agent=worker provider=claude logical_bytes=4096 allocated_bytes=0 file_count=1',
    ]

    v2_rows = [
        {
            'project': 'shared',
            'agent': None,
            'provider': 'codex',
            'logical_bytes': 4096,
            'allocated_bytes': 4096,
            'file_count': 1,
        },
        {
            'project': 'project_10',
            'agent': 'lab',
            'provider': 'codex',
            'logical_bytes': 4096,
            'allocated_bytes': 4096,
            'file_count': 1,
        },
        {
            'project': 'project_2',
            'agent': 'lab',
            'provider': 'codex',
            'logical_bytes': 4096,
            'allocated_bytes': 4096,
            'file_count': 1,
        },
        {
            'project': 'project_1',
            'agent': 'lab',
            'provider': 'codex',
            'logical_bytes': 20480,
            'allocated_bytes': 16384,
            'file_count': 5,
        },
    ]
    v2_lines = render_doctor_storage_allocated(
        _sample_allocated_payload(schema_version=2, scope='projects', rebuildable_cache=v2_rows)
    )
    v2_reversed = render_doctor_storage_allocated(
        _sample_allocated_payload(
            schema_version=2,
            scope='projects',
            rebuildable_cache=list(reversed(v2_rows)),
        )
    )
    assert v2_lines == v2_reversed
    v2_cache_lines = [line for line in v2_lines if line.startswith('storage_rebuildable_cache')]
    assert v2_cache_lines == [
        'storage_rebuildable_cache_note: inventory only; not an estimate of reclaimable space',
        'storage_rebuildable_cache: project=project_1 agent=lab provider=codex logical_bytes=20480 allocated_bytes=16384 file_count=5',
        'storage_rebuildable_cache: project=project_2 agent=lab provider=codex logical_bytes=4096 allocated_bytes=4096 file_count=1',
        'storage_rebuildable_cache: project=project_10 agent=lab provider=codex logical_bytes=4096 allocated_bytes=4096 file_count=1',
        'storage_rebuildable_cache: project=shared agent=unknown provider=codex logical_bytes=4096 allocated_bytes=4096 file_count=1',
    ]


def test_render_doctor_storage_allocated_rebuildable_cache_unknown_metrics_and_malformed_reports() -> None:
    unknown_alloc_lines = render_doctor_storage_allocated(
        _sample_allocated_payload(
            schema_version=2,
            scope='projects',
            coverage='unsupported',
            allocated_bytes=None,
            directory_bytes=None,
            shared_bytes=None,
            rebuildable_cache=[
                {
                    'project': 'project_2',
                    'agent': 'lab',
                    'provider': 'codex',
                    'logical_bytes': 4096,
                    'allocated_bytes': None,
                    'file_count': 1,
                },
                {
                    'project': 'project_1',
                    'agent': 'lab',
                    'provider': 'codex',
                    'logical_bytes': 16384,
                    'allocated_bytes': None,
                    'file_count': 2,
                },
                {
                    'project': 'project_1',
                    'agent': 'worker',
                    'provider': 'claude',
                    'logical_bytes': 16384,
                    'allocated_bytes': None,
                    'file_count': 5,
                },
            ],
        )
    )
    unknown_cache_lines = [line for line in unknown_alloc_lines if line.startswith('storage_rebuildable_cache')]
    assert unknown_cache_lines == [
        'storage_rebuildable_cache_note: inventory only; not an estimate of reclaimable space',
        'storage_rebuildable_cache: project=project_1 agent=worker provider=claude logical_bytes=16384 allocated_bytes=unknown file_count=5',
        'storage_rebuildable_cache: project=project_1 agent=lab provider=codex logical_bytes=16384 allocated_bytes=unknown file_count=2',
        'storage_rebuildable_cache: project=project_2 agent=lab provider=codex logical_bytes=4096 allocated_bytes=unknown file_count=1',
    ]

    for bad_cache in ('not-a-list', {'project': 'project'}, 123, None):
        lines = render_doctor_storage_allocated(_sample_allocated_payload(rebuildable_cache=bad_cache))
        assert not any(line.startswith('storage_rebuildable_cache') for line in lines)

    malformed_lines = render_doctor_storage_allocated(
        _sample_allocated_payload(
            schema_version=2,
            scope='projects',
            errors_by_reason={'/private/secret/dir': True, 'vanished': -2},
            rebuildable_cache=[
                None,
                'not-a-row',
                42,
                {},
                {'unrelated': '/private/unrelated'},
                {
                    'project': '/private/repo',
                    'agent': '../secret',
                    'provider': 'bad/provider',
                    'logical_bytes': 'bad',
                    'allocated_bytes': True,
                    'file_count': -3,
                },
                {
                    'project': 'project_2',
                    'agent': 'lab.1',
                    'provider': 'gemini',
                    'logical_bytes': 8192,
                    'allocated_bytes': None,
                    'file_count': 2,
                },
            ],
        )
    )
    assert 'storage_error: reason=unknown_reason count=unknown' in malformed_lines
    assert 'storage_error: reason=vanished count=unknown' in malformed_lines
    malformed_cache_lines = [line for line in malformed_lines if line.startswith('storage_rebuildable_cache')]
    assert malformed_cache_lines == [
        'storage_rebuildable_cache_note: inventory only; not an estimate of reclaimable space',
        'storage_rebuildable_cache: project=project_2 agent=lab.1 provider=gemini logical_bytes=8192 allocated_bytes=unknown file_count=2',
        'storage_rebuildable_cache: project=unknown agent=unknown provider=unknown logical_bytes=unknown allocated_bytes=unknown file_count=unknown',
    ]
    for forbidden in ('/private/repo', '/private/secret', '/private/unrelated', '../secret', 'bad/provider'):
        assert all(forbidden not in line for line in malformed_lines)


def test_phase2_doctor_storage_allocated_sanitizes_errors_and_suppresses_causes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    def raise_with_cause(*, cwd=None, project=None):
        del cwd, project
        try:
            raise PermissionError(13, 'Permission denied', '/private/home/alice/secret-key.json')
        except PermissionError as cause:
            raise ValueError('cannot inspect /private/home/alice/secret-repo') from cause

    monkeypatch.setattr(phase2_module, 'doctor_storage_allocated', raise_with_cause)
    stdout = StringIO()
    stderr = StringIO()
    code = maybe_handle_phase2(['doctor', 'storage', '--allocated', '--json'], cwd=tmp_path, stdout=stdout, stderr=stderr)
    assert code == 1
    assert stdout.getvalue() == ''
    err_text = stderr.getvalue()
    assert 'command_status: failed' in err_text
    assert 'error: invalid or unavailable project' in err_text
    assert 'error_cause:' not in err_text
    assert '/private/home/alice' not in err_text
    assert 'secret-key.json' not in err_text
    assert 'secret-repo' not in err_text

    def raise_permission(*, cwd=None, project=None):
        del cwd, project
        raise PermissionError(13, 'Permission denied', '/private/vault/.ccb')

    monkeypatch.setattr(phase2_module, 'doctor_storage_allocated', raise_permission)
    stdout = StringIO()
    stderr = StringIO()
    code = maybe_handle_phase2(['doctor', 'storage', '--allocated'], cwd=tmp_path, stdout=stdout, stderr=stderr)
    assert code == 1
    assert stdout.getvalue() == ''
    assert stderr.getvalue().strip() == 'command_status: failed\nerror: permission denied'

    stdout = StringIO()
    stderr = StringIO()
    code = maybe_handle_phase2(
        ['doctor', 'storage', '--allocated', '--project', '/private/secret/repo'],
        cwd=tmp_path,
        stdout=stdout,
        stderr=stderr,
    )
    assert code == 2
    assert stdout.getvalue() == ''
    assert 'command_status: invalid' in stderr.getvalue()
    assert 'invalid doctor storage command' in stderr.getvalue()
    assert '/private/secret/repo' not in stderr.getvalue()

    for detail in (r'bad C:\Users\alice\secret\repo', 'bad ~/private/repo', 'token=PRIVATE', '/path with spaces'):
        assert sanitize_doctor_storage_error(ValueError(detail)) == 'invalid or unavailable project'
    assert sanitize_doctor_storage_error(FileNotFoundError(2, 'No such file', '/private/missing')) == 'project path not found'


def test_allocated_cold_start_creates_no_home_logs_or_project_state(tmp_path: Path) -> None:
    root = tmp_path / 'project'
    (root / '.ccb').mkdir(parents=True)
    home = tmp_path / 'fresh-home'
    home.mkdir()
    cli = Path(__file__).resolve().parents[1] / 'ccb.py'
    result = subprocess.run(
        [sys.executable, '-B', str(cli), 'doctor', 'storage', '--allocated', '--json'],
        cwd=root,
        env={
            'PATH': os.environ['PATH'], 'HOME': str(home), 'USERPROFILE': str(home),
            'CCB_SOURCE_ALLOWED_ROOTS': str(tmp_path), 'XDG_STATE_HOME': str(home / 'state'),
        },
        capture_output=True, text=True, timeout=10, check=True,
    )
    assert json.loads(result.stdout)['file_count'] == 0
    assert not list(home.iterdir())
    assert not list((root / '.ccb').iterdir())


def test_phase2_doctor_storage_allocated_real_readonly_sandbox_has_no_side_effects(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    sandbox_home = tmp_path / 'home'
    sandbox_home.mkdir()
    monkeypatch.setenv('HOME', str(sandbox_home))
    monkeypatch.setenv('XDG_STATE_HOME', str(sandbox_home / '.local' / 'state'))
    monkeypatch.setenv('XDG_CACHE_HOME', str(sandbox_home / '.cache'))
    monkeypatch.setenv('XDG_DATA_HOME', str(sandbox_home / '.local' / 'share'))
    monkeypatch.setenv('XDG_CONFIG_HOME', str(sandbox_home / '.config'))

    project_root = tmp_path / 'offline-project'
    session_file = project_root / '.ccb' / 'agents' / 'agent1' / 'provider-state' / 'codex' / 'session.jsonl'
    session_file.parent.mkdir(parents=True)
    session_file.write_bytes(b'x' * 4096)

    outside_sentinel = tmp_path / 'outside-sentinel.txt'
    outside_sentinel.write_text('untouched-sentinel', encoding='utf-8')
    unrelated_cwd = tmp_path / 'unrelated-cwd'
    unrelated_cwd.mkdir()

    before_tree = _snapshot_tree(project_root)

    stdout = StringIO()
    stderr = StringIO()
    code = maybe_handle_phase2(
        ['--project', str(project_root), 'doctor', 'storage', '--allocated', '--json'],
        cwd=unrelated_cwd,
        stdout=stdout,
        stderr=stderr,
    )

    assert code == 0, stderr.getvalue()
    assert stderr.getvalue() == ''
    payload = json.loads(stdout.getvalue())
    assert payload['schema_version'] == 1
    assert payload['report'] == 'storage_allocated'
    assert payload['scope'] == 'project'
    assert payload['coverage'] in {'complete', 'partial', 'unsupported'}
    assert isinstance(payload['logical_bytes'], int)
    assert payload['logical_bytes'] >= 4096
    assert isinstance(payload['file_count'], int)
    assert payload['file_count'] >= 1
    assert str(project_root) not in stdout.getvalue()
    assert 'outside-sentinel.txt' not in stdout.getvalue()
    assert 'untouched-sentinel' not in stdout.getvalue()
    assert _snapshot_tree(project_root) == before_tree
    assert not (project_root / '.ccb' / 'project.json').exists()
    assert not (project_root / '.ccb' / 'ccb.config').exists()
    assert not (unrelated_cwd / '.ccb').exists()
    assert outside_sentinel.read_text(encoding='utf-8') == 'untouched-sentinel'


def test_v1_doctor_storage_and_legacy_callers_keep_existing_semantics(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    v1_cmd = ParsedDoctorCommand(project=None, storage=True, json_output=False)
    allocated_cmd = ParsedDoctorCommand(project=None, storage=True, json_output=False, allocated=True)
    plain_doctor_cmd = ParsedDoctorCommand(project=None)

    assert v1_cmd.allocated is False
    assert should_bootstrap_if_missing(plain_doctor_cmd) is True
    assert should_bootstrap_if_missing(v1_cmd) is True
    assert should_bootstrap_if_missing(allocated_cmd) is False

    seen: list[str] = []
    services = SimpleNamespace(
        doctor_storage_summary=lambda ctx, *, compact=False: (
            seen.append(f'v1:{compact}'),
            {'schema_version': 1, 'total_bytes': 0, 'total_count': 0},
        )[1],
        doctor_storage_allocated=lambda *, cwd=None, project=None: (
            seen.append(f'allocated:{cwd}:{project}'),
            _sample_allocated_payload(),
        )[1],
        render_doctor_storage=lambda payload: ('storage_status: ok',),
        render_doctor_storage_allocated=render_doctor_storage_allocated,
        write_lines=lambda out, lines: out.write('\n'.join(lines) + '\n'),
    )
    context = SimpleNamespace(cwd=tmp_path, project=SimpleNamespace(project_root=tmp_path))

    # Legacy caller without an `allocated` attribute still enters v1 path.
    out_legacy = StringIO()
    assert handle_doctor(context, SimpleNamespace(bundle=False, storage=True, json_output=False), out_legacy, services) == 0
    assert out_legacy.getvalue() == 'storage_status: ok\n'

    # Direct handle_doctor with allocated=True enters allocated path without calling v1.
    out_alloc = StringIO()
    assert handle_doctor(context, ParsedDoctorCommand(project=None, storage=True, json_output=True, allocated=True), out_alloc, services) == 0
    assert json.loads(out_alloc.getvalue())['report'] == 'storage_allocated'
    assert seen == ['v1:True', f'allocated:{tmp_path}:None']

    # End-to-end phase2 v1 doctor storage still uses doctor_storage_summary and never calls allocated.
    project_root = tmp_path / 'v1-repo'
    project_root.mkdir()
    v1_calls: list[bool] = []
    monkeypatch.setattr(
        phase2_module,
        'doctor_storage_allocated',
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError('v1 command must not call allocated scanner')),
    )
    monkeypatch.setattr(
        phase2_module,
        'doctor_storage_summary',
        lambda ctx, *, compact=False: (
            v1_calls.append(compact),
            {
                'schema_version': 1,
                'project': str(ctx.project.project_root),
                'project_id': ctx.project.project_id,
                'runtime_root_kind': 'project',
                'runtime_state_root': str(ctx.paths.runtime_state_root),
                'shared_cache_root': '',
                'shared_cache_root_usable': False,
                'shared_cache_status': 'disabled',
                'shared_cache_reason': 'not_implemented',
                'total_bytes': 0,
                'total_count': 0,
                'by_class': {},
                'by_provider': {},
                'by_agent': {},
                'entries': [],
            },
        )[1],
    )

    out_v1 = StringIO()
    err_v1 = StringIO()
    code = maybe_handle_phase2(['doctor', 'storage', '--json'], cwd=project_root, stdout=out_v1, stderr=err_v1)
    assert code == 0, err_v1.getvalue()
    assert v1_calls == [False]
    assert json.loads(out_v1.getvalue())['schema_version'] == 1
