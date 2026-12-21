from __future__ import annotations

import json
import os
import subprocess
import sys
from io import StringIO
from pathlib import Path

import pytest

import cli.phase2 as phase2_module
from cli.entrypoint_runtime import run_cli_entrypoint
from cli.models import ParsedDoctorCommand
from cli.parser import CliParser, CliUsageError
from cli.phase2 import maybe_handle_phase2
from cli.render import render_doctor_resources
from cli.services.doctor_resources import sanitize_doctor_resources_error


def _sample_resources_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        'schema_version': 1,
        'report': 'resources',
        'observed_at': '2026-12-14T00:00:00+00:00',
        'scope': 'project',
        'platform': 'linux',
        'coverage': 'complete',
        'errors_by_reason': {},
        'process_count': 3,
        'pss_bytes': 40960,
        'swap_pss_bytes': 4096,
        'rss_bytes': 65536,
        'footprint_bytes': None,
        'by_role': {
            'core': {
                'process_count': 1,
                'pss_bytes': 12288,
                'swap_pss_bytes': 0,
                'rss_bytes': 16384,
                'footprint_bytes': None,
            },
            'provider': {
                'process_count': 2,
                'pss_bytes': 28672,
                'swap_pss_bytes': 4096,
                'rss_bytes': 49152,
                'footprint_bytes': None,
            },
        },
        'by_agent': {
            'agent1': {
                'process_count': 2,
                'pss_bytes': 28672,
                'swap_pss_bytes': 4096,
                'rss_bytes': 49152,
                'footprint_bytes': None,
            },
        },
        'by_provider': {
            'codex': {
                'process_count': 2,
                'pss_bytes': 28672,
                'swap_pss_bytes': 4096,
                'rss_bytes': 49152,
                'footprint_bytes': None,
            },
        },
    }
    payload.update(overrides)
    return payload


def test_parse_doctor_resources_and_strict_flag_rejection() -> None:
    parser = CliParser()

    assert parser.parse(['doctor', 'resources']) == ParsedDoctorCommand(
        project=None,
        resources=True,
        json_output=False,
    )
    assert parser.parse(['doctor', 'resources', '--json']) == ParsedDoctorCommand(
        project=None,
        resources=True,
        json_output=True,
    )
    assert parser.parse(['--project', '/tmp/demo', 'doctor', 'resources']) == ParsedDoctorCommand(
        project='/tmp/demo',
        resources=True,
        json_output=False,
    )
    assert parser.parse(['--project', '/tmp/demo', 'doctor', 'resources', '--json']) == ParsedDoctorCommand(
        project='/tmp/demo',
        resources=True,
        json_output=True,
    )

    with pytest.raises(CliUsageError, match='invalid doctor resources command') as exc_post_project:
        parser.parse(['doctor', 'resources', '--project', '/private/secret-proj'])
    assert '/private/secret-proj' not in str(exc_post_project.value)

    for bad_argv in (
        ['doctor', 'resources', '--json', '--json'],
        ['doctor', 'resources', '--allocated'],
        ['doctor', 'resources', '--global'],
        ['doctor', 'resources', '--all'],
        ['doctor', 'resources', '--output'],
        ['doctor', 'resources', '--pid', '1234'],
        ['doctor', 'resources', '--jso'],
        ['doctor', 'resources', 'extra'],
        ['doctor', '--resources'],
    ):
        with pytest.raises(CliUsageError):
            parser.parse(bad_argv)


def test_run_cli_entrypoint_prints_doctor_resources_help() -> None:
    for argv in (
        ['doctor', 'resources', '--help'],
        ['doctor', 'resources', 'help'],
        ['--project', '/tmp/demo', 'doctor', 'resources', '--json', '--help'],
    ):
        stdout = StringIO()
        stderr = StringIO()
        code = run_cli_entrypoint(
            argv,
            version='8.7.26',
            script_root=Path('/tmp/ccb'),
            cwd=Path('/tmp/project'),
            stdout=stdout,
            stderr=stderr,
        )
        assert code == 0
        assert stderr.getvalue() == ''
        assert 'usage: ccb doctor resources [--json]' in stdout.getvalue()
        assert 'ccb doctor resources --json' in stdout.getvalue()


def test_render_doctor_resources_macos_partial_and_unsupported() -> None:
    mac_lines = render_doctor_resources(
        _sample_resources_payload(
            platform='macos',
            coverage='complete',
            process_count=3,
            pss_bytes=None,
            swap_pss_bytes=None,
            rss_bytes=65536,
            footprint_bytes=49152,
            by_role={
                'provider': {
                    'process_count': 2,
                    'pss_bytes': None,
                    'swap_pss_bytes': None,
                    'rss_bytes': 49152,
                    'footprint_bytes': 36864,
                },
                'core': {
                    'process_count': 1,
                    'pss_bytes': None,
                    'swap_pss_bytes': None,
                    'rss_bytes': 16384,
                    'footprint_bytes': 12288,
                },
            },
            by_agent={
                'agent1': {
                    'process_count': 2,
                    'pss_bytes': None,
                    'swap_pss_bytes': None,
                    'rss_bytes': 49152,
                    'footprint_bytes': 36864,
                },
            },
            by_provider={
                'claude': {
                    'process_count': 2,
                    'pss_bytes': None,
                    'swap_pss_bytes': None,
                    'rss_bytes': 49152,
                    'footprint_bytes': 36864,
                },
            },
        )
    )
    assert 'resources_platform: macos' in mac_lines
    assert 'resources_coverage: complete' in mac_lines
    assert 'resources_observed_at: 2026-12-14T00:00:00+00:00' in mac_lines
    assert 'resources_process_count: 3' in mac_lines
    assert 'resources_pss_bytes: unknown' in mac_lines
    assert 'resources_swap_pss_bytes: unknown' in mac_lines
    assert 'resources_rss_bytes: 65536' in mac_lines
    assert 'resources_footprint_bytes: 49152' in mac_lines
    assert (
        'resources_role: role=core process_count=1 pss_bytes=unknown '
        'swap_pss_bytes=unknown rss_bytes=16384 footprint_bytes=12288'
    ) in mac_lines
    assert (
        'resources_role: role=provider process_count=2 pss_bytes=unknown '
        'swap_pss_bytes=unknown rss_bytes=49152 footprint_bytes=36864'
    ) in mac_lines
    assert mac_lines.index(
        'resources_role: role=core process_count=1 pss_bytes=unknown '
        'swap_pss_bytes=unknown rss_bytes=16384 footprint_bytes=12288'
    ) < mac_lines.index(
        'resources_role: role=provider process_count=2 pss_bytes=unknown '
        'swap_pss_bytes=unknown rss_bytes=49152 footprint_bytes=36864'
    )
    assert (
        'resources_agent: agent=agent1 process_count=2 pss_bytes=unknown '
        'swap_pss_bytes=unknown rss_bytes=49152 footprint_bytes=36864'
    ) in mac_lines
    assert (
        'resources_provider: provider=claude process_count=2 pss_bytes=unknown '
        'swap_pss_bytes=unknown rss_bytes=49152 footprint_bytes=36864'
    ) in mac_lines

    partial_lines = render_doctor_resources(
        _sample_resources_payload(
            platform='linux',
            coverage='partial',
            process_count=2,
            pss_bytes=None,
            swap_pss_bytes=4096,
            rss_bytes=32768,
            footprint_bytes=None,
            errors_by_reason={
                'process_gone': 1,
                'permission_denied': 2,
                '/private/secret/proc': 1,
            },
            by_role={
                'unattributed': {
                    'process_count': 1,
                    'pss_bytes': None,
                    'swap_pss_bytes': 0,
                    'rss_bytes': 8192,
                    'footprint_bytes': None,
                },
                'tool': {
                    'process_count': 1,
                    'pss_bytes': None,
                    'swap_pss_bytes': 4096,
                    'rss_bytes': 24576,
                    'footprint_bytes': None,
                },
            },
            by_agent={},
            by_provider={},
        )
    )
    assert 'resources_coverage: partial' in partial_lines
    assert 'resources_pss_bytes: unknown' in partial_lines
    assert 'resources_swap_pss_bytes: 4096' in partial_lines
    assert 'resources_rss_bytes: 32768' in partial_lines
    assert 'resources_footprint_bytes: unknown' in partial_lines
    assert 'resources_error: reason=permission_denied count=2' in partial_lines
    assert 'resources_error: reason=process_gone count=1' in partial_lines
    assert 'resources_error: reason=unknown_reason count=1' in partial_lines
    assert all('/private/secret/proc' not in line for line in partial_lines)
    assert partial_lines.index(
        'resources_role: role=tool process_count=1 pss_bytes=unknown '
        'swap_pss_bytes=4096 rss_bytes=24576 footprint_bytes=unknown'
    ) < partial_lines.index(
        'resources_role: role=unattributed process_count=1 pss_bytes=unknown '
        'swap_pss_bytes=0 rss_bytes=8192 footprint_bytes=unknown'
    )

    unsupported_lines = render_doctor_resources(
        _sample_resources_payload(
            platform='unsupported',
            coverage='unsupported',
            errors_by_reason={'platform_unsupported': 1},
            process_count=None,
            pss_bytes=None,
            swap_pss_bytes=None,
            rss_bytes=None,
            footprint_bytes=None,
            by_role={},
            by_agent={},
            by_provider={},
        )
    )
    assert 'resources_platform: unsupported' in unsupported_lines
    assert 'resources_coverage: unsupported' in unsupported_lines
    assert 'resources_process_count: unknown' in unsupported_lines
    assert 'resources_pss_bytes: unknown' in unsupported_lines
    assert 'resources_swap_pss_bytes: unknown' in unsupported_lines
    assert 'resources_rss_bytes: unknown' in unsupported_lines
    assert 'resources_footprint_bytes: unknown' in unsupported_lines
    assert 'resources_error: reason=platform_unsupported count=1' in unsupported_lines


def test_render_doctor_resources_multiproject_per_project_coverage_reasons_and_distinction() -> None:
    lines = render_doctor_resources(
        _sample_resources_payload(
            schema_version=2,
            scope='projects',
            platform='linux',
            coverage='partial',
            errors_by_reason={
                'stale_runtime': 2,
                'pane_pid_missing': 1,
                'runtime_root_missing': 1,
            },
            process_count=6,
            pss_bytes=40960,
            swap_pss_bytes=0,
            rss_bytes=90112,
            footprint_bytes=None,
            by_agent={},
            by_role={},
            by_provider={},
            by_project={
                'project_10': {
                    'coverage': 'complete',
                    'errors_by_reason': {},
                    'process_count': 1,
                    'pss_bytes': None,
                    'swap_pss_bytes': None,
                    'rss_bytes': 16384,
                    'footprint_bytes': 12288,
                    'by_agent': {},
                },
                'shared': {
                    'process_count': 2,
                    'pss_bytes': 12288,
                    'swap_pss_bytes': 0,
                    'rss_bytes': 24576,
                    'footprint_bytes': None,
                },
                'project_3': {
                    'coverage': 'partial',
                    'errors_by_reason': {
                        'runtime_root_missing': 1,
                        'pane_pid_missing': 1,
                    },
                    'process_count': 1,
                    'pss_bytes': 8192,
                    'swap_pss_bytes': 0,
                    'rss_bytes': 16384,
                    'footprint_bytes': None,
                    'by_agent': {
                        'worker': {
                            'process_count': 1,
                            'pss_bytes': 8192,
                            'swap_pss_bytes': 0,
                            'rss_bytes': 16384,
                            'footprint_bytes': None,
                        },
                    },
                },
                'project_2': {
                    'coverage': 'partial',
                    'errors_by_reason': {'stale_runtime': 2},
                    'process_count': None,
                    'pss_bytes': None,
                    'swap_pss_bytes': None,
                    'rss_bytes': None,
                    'footprint_bytes': None,
                    'by_agent': {},
                },
                'project_1': {
                    'coverage': 'complete',
                    'errors_by_reason': {},
                    'process_count': 2,
                    'pss_bytes': 20480,
                    'swap_pss_bytes': 0,
                    'rss_bytes': 32768,
                    'footprint_bytes': None,
                    'by_agent': {
                        'worker': {
                            'process_count': 2,
                            'pss_bytes': 20480,
                            'swap_pss_bytes': 0,
                            'rss_bytes': 32768,
                            'footprint_bytes': None,
                        },
                    },
                },
            },
        )
    )
    project_section = [
        line
        for line in lines
        if line.startswith(('resources_project:', 'resources_agent: project=', 'resources_error: project='))
    ]
    assert project_section == [
        'resources_project: project=project_1 coverage=complete process_count=2 pss_bytes=20480 swap_pss_bytes=0 rss_bytes=32768 footprint_bytes=unknown',
        'resources_agent: project=project_1 agent=worker process_count=2 pss_bytes=20480 swap_pss_bytes=0 rss_bytes=32768 footprint_bytes=unknown',
        'resources_project: project=project_2 coverage=partial process_count=unknown pss_bytes=unknown swap_pss_bytes=unknown rss_bytes=unknown footprint_bytes=unknown',
        'resources_error: project=project_2 reason=stale_runtime count=2',
        'resources_project: project=project_3 coverage=partial process_count=1 pss_bytes=8192 swap_pss_bytes=0 rss_bytes=16384 footprint_bytes=unknown',
        'resources_error: project=project_3 reason=pane_pid_missing count=1',
        'resources_error: project=project_3 reason=runtime_root_missing count=1',
        'resources_agent: project=project_3 agent=worker process_count=1 pss_bytes=8192 swap_pss_bytes=0 rss_bytes=16384 footprint_bytes=unknown',
        'resources_project: project=project_10 coverage=complete process_count=1 pss_bytes=unknown swap_pss_bytes=unknown rss_bytes=16384 footprint_bytes=12288',
        'resources_project: project=shared process_count=2 pss_bytes=12288 swap_pss_bytes=0 rss_bytes=24576 footprint_bytes=unknown',
    ]
    assert not any(line.startswith('resources_error: project=project_1 ') for line in lines)
    assert not any(line.startswith('resources_error: project=shared ') for line in lines)


def test_render_doctor_resources_multiproject_legacy_and_malformed_buckets() -> None:
    legacy_lines = render_doctor_resources(
        _sample_resources_payload(
            schema_version=2,
            scope='projects',
            by_agent={},
            by_role={},
            by_provider={},
            by_project={
                'project_1': {
                    'process_count': 1,
                    'pss_bytes': 4096,
                    'swap_pss_bytes': 0,
                    'rss_bytes': 8192,
                    'footprint_bytes': None,
                    'by_agent': {},
                },
                'shared': {
                    'process_count': 1,
                    'pss_bytes': 4096,
                    'swap_pss_bytes': 0,
                    'rss_bytes': 8192,
                    'footprint_bytes': None,
                },
            },
        )
    )
    assert (
        'resources_project: project=project_1 process_count=1 pss_bytes=4096 '
        'swap_pss_bytes=0 rss_bytes=8192 footprint_bytes=unknown'
    ) in legacy_lines
    assert (
        'resources_project: project=shared process_count=1 pss_bytes=4096 '
        'swap_pss_bytes=0 rss_bytes=8192 footprint_bytes=unknown'
    ) in legacy_lines
    assert all('coverage=' not in line for line in legacy_lines)
    assert all('resources_error: project=' not in line for line in legacy_lines)

    malformed_lines = render_doctor_resources(
        _sample_resources_payload(
            schema_version=2,
            scope='projects',
            coverage='partial',
            by_agent={},
            by_role={},
            by_provider={},
            by_project={
                'project_1': {
                    'coverage': '/private/secret',
                    'errors_by_reason': {
                        '/private/proc': 1,
                        'stale_runtime': True,
                        'pane_pid_missing': -2,
                    },
                    'process_count': False,
                    'pss_bytes': 'bad',
                    'swap_pss_bytes': None,
                    'rss_bytes': -1,
                    'footprint_bytes': None,
                },
                'project_2': {
                    'coverage': None,
                    'errors_by_reason': 'not-a-dict',
                    'process_count': 0,
                    'pss_bytes': 0,
                    'swap_pss_bytes': 0,
                    'rss_bytes': 0,
                    'footprint_bytes': None,
                },
                'project_3': 'not-a-mapping',
                'shared': {
                    'coverage': 'partial',
                    'errors_by_reason': {'stale_runtime': 1},
                    'process_count': 1,
                    'pss_bytes': 4096,
                    'swap_pss_bytes': 0,
                    'rss_bytes': 8192,
                    'footprint_bytes': None,
                },
                '/private/repo': {
                    'coverage': 'partial',
                    'errors_by_reason': {'stale_runtime': 1},
                    'process_count': None,
                    'pss_bytes': None,
                    'swap_pss_bytes': None,
                    'rss_bytes': None,
                    'footprint_bytes': None,
                },
            },
        )
    )
    project_section = [
        line
        for line in malformed_lines
        if line.startswith(('resources_project:', 'resources_error: project='))
    ]
    assert project_section == [
        'resources_project: project=project_1 coverage=unknown process_count=unknown pss_bytes=unknown swap_pss_bytes=unknown rss_bytes=unknown footprint_bytes=unknown',
        'resources_error: project=project_1 reason=pane_pid_missing count=unknown',
        'resources_error: project=project_1 reason=stale_runtime count=unknown',
        'resources_error: project=project_1 reason=unknown_reason count=1',
        'resources_project: project=project_2 coverage=unknown process_count=0 pss_bytes=0 swap_pss_bytes=0 rss_bytes=0 footprint_bytes=unknown',
        'resources_project: project=shared process_count=1 pss_bytes=4096 swap_pss_bytes=0 rss_bytes=8192 footprint_bytes=unknown',
        'resources_project: project=unknown coverage=partial process_count=unknown pss_bytes=unknown swap_pss_bytes=unknown rss_bytes=unknown footprint_bytes=unknown',
        'resources_error: project=unknown reason=stale_runtime count=1',
    ]
    for forbidden in ('/private/secret', '/private/proc', '/private/repo'):
        assert all(forbidden not in line for line in malformed_lines)


def test_phase2_doctor_resources_sanitizes_errors_and_invalid_options(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    def raise_with_cause(*, cwd=None, project=None):
        del cwd, project
        try:
            raise PermissionError(13, 'Permission denied', '/private/home/alice/secret-key.json')
        except PermissionError as cause:
            raise ValueError('cannot inspect /private/home/alice/secret-repo') from cause

    monkeypatch.setattr(phase2_module, 'doctor_resources', raise_with_cause)
    stdout = StringIO()
    stderr = StringIO()
    code = maybe_handle_phase2(['doctor', 'resources', '--json'], cwd=tmp_path, stdout=stdout, stderr=stderr)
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

    monkeypatch.setattr(phase2_module, 'doctor_resources', raise_permission)
    stdout = StringIO()
    stderr = StringIO()
    code = maybe_handle_phase2(['doctor', 'resources'], cwd=tmp_path, stdout=stdout, stderr=stderr)
    assert code == 1
    assert stdout.getvalue() == ''
    assert stderr.getvalue().strip() == 'command_status: failed\nerror: permission denied'

    stdout = StringIO()
    stderr = StringIO()
    code = maybe_handle_phase2(
        ['doctor', 'resources', '--project', '/private/secret/repo'],
        cwd=tmp_path,
        stdout=stdout,
        stderr=stderr,
    )
    assert code == 2
    assert stdout.getvalue() == ''
    assert 'command_status: invalid' in stderr.getvalue()
    assert 'invalid doctor resources command' in stderr.getvalue()
    assert '/private/secret/repo' not in stderr.getvalue()

    for detail in (r'bad C:\Users\alice\secret\repo', 'bad ~/private/repo', 'token=PRIVATE', '/path with spaces'):
        assert sanitize_doctor_resources_error(ValueError(detail)) == 'invalid or unavailable project'
    assert sanitize_doctor_resources_error(FileNotFoundError(2, 'No such file', '/private/missing')) == 'project path not found'
    assert sanitize_doctor_resources_error(OSError(5, 'I/O error', '/proc/1/smaps_rollup')) == 'resource scan I/O error'
    assert sanitize_doctor_resources_error(RuntimeError('/proc/123/cmdline')) == 'resource memory scan failed'


def test_resources_cold_start_creates_no_home_logs_or_project_state(tmp_path: Path) -> None:
    root = tmp_path / 'project'
    (root / '.ccb').mkdir(parents=True)
    caller_cwd = tmp_path / 'unrelated-cwd'
    caller_cwd.mkdir()
    no_ccb_dir = tmp_path / 'no-ccb-project'
    no_ccb_dir.mkdir()
    home = tmp_path / 'fresh-home'
    home.mkdir()
    cli = Path(__file__).resolve().parents[1] / 'ccb.py'
    env = {
        'PATH': os.environ['PATH'],
        'HOME': str(home),
        'USERPROFILE': str(home),
        'CCB_SOURCE_ALLOWED_ROOTS': str(tmp_path),
        'XDG_STATE_HOME': str(home / 'state'),
        'XDG_CACHE_HOME': str(home / 'cache'),
        'XDG_DATA_HOME': str(home / 'data'),
        'XDG_CONFIG_HOME': str(home / 'config'),
    }

    res_json = subprocess.run(
        [sys.executable, '-B', str(cli), 'doctor', 'resources', '--json'],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    assert res_json.stderr == ''
    payload = json.loads(res_json.stdout)
    assert payload['schema_version'] == 1
    assert payload['report'] == 'resources'
    assert payload['scope'] == 'project'
    assert payload['platform'] in {'linux', 'macos', 'unsupported'}
    assert payload['coverage'] in {'partial', 'unsupported'}
    assert isinstance(payload['observed_at'], str) and payload['observed_at']
    assert payload['process_count'] is None
    assert payload['pss_bytes'] is None
    assert payload['swap_pss_bytes'] is None
    assert payload['rss_bytes'] is None
    assert payload['footprint_bytes'] is None
    assert isinstance(payload['errors_by_reason'], dict) and payload['errors_by_reason']
    if payload['platform'] != 'unsupported':
        assert 'project_untrusted' in payload['errors_by_reason']
    assert str(root) not in res_json.stdout
    assert str(home) not in res_json.stdout
    assert not list(home.iterdir())
    assert not list((root / '.ccb').iterdir())

    res_text = subprocess.run(
        [sys.executable, '-B', str(cli), '--project', str(root), 'doctor', 'resources'],
        cwd=caller_cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    assert res_text.stderr == ''
    assert 'resources_report: resources' in res_text.stdout
    assert 'resources_process_count: unknown' in res_text.stdout
    assert 'resources_pss_bytes: unknown' in res_text.stdout
    assert 'resources_footprint_bytes: unknown' in res_text.stdout
    assert 'resources_error: reason=' in res_text.stdout
    assert str(root) not in res_text.stdout
    assert str(caller_cwd) not in res_text.stdout
    assert str(home) not in res_text.stdout
    assert not (caller_cwd / '.ccb').exists()
    assert not list(home.iterdir())
    assert not list((root / '.ccb').iterdir())

    res_missing = subprocess.run(
        [sys.executable, '-B', str(cli), '--project', str(no_ccb_dir), 'doctor', 'resources', '--json'],
        cwd=caller_cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert res_missing.returncode == 1
    assert res_missing.stdout == ''
    assert 'command_status: failed' in res_missing.stderr
    assert 'error: invalid or unavailable project' in res_missing.stderr
    assert str(no_ccb_dir) not in res_missing.stderr
    assert str(home) not in res_missing.stderr
    assert not (no_ccb_dir / '.ccb').exists()
    assert not list(home.iterdir())
