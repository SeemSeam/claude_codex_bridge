from __future__ import annotations

from io import StringIO
import itertools
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time

import pytest

from cli import entrypoint_runtime
from cli.services import storage_reminders as reminders


_HOUR = 3600
_NOW = 1_800_000_000.0
_DEFAULTS = {'mode': 'age', 'retention_days': 7, 'keep_last': 1, 'auto_check': True, 'threshold_gb': 1}
_REVIEW = 'Review storage: ccb config ui'
_unexpected: list[dict] = []


class _Tty(StringIO):
    def isatty(self) -> bool:
        return True


class _Closed(_Tty):
    def write(self, text: str) -> int:
        raise OSError('closed')


class _Usage:
    def __init__(self, *, free: int, total: int) -> None:
        self.free = free
        self.total = total
        self.used = total - free


@pytest.fixture(autouse=True)
def _no_unexpected_daily_check():
    _unexpected.clear()
    yield
    assert _unexpected == []


@pytest.fixture
def home(monkeypatch, tmp_path: Path) -> Path:
    config = tmp_path / 'config'
    monkeypatch.setenv('XDG_CONFIG_HOME', str(config))
    monkeypatch.delenv('CCB_NO_ATTACH', raising=False)
    return config / 'ccb'


def test_inventory_does_not_replace_or_renew_candidates(home, monkeypatch):
    monkeypatch.setattr(reminders, 'check_free_space', lambda roots: {'low_count': 0})
    assert reminders.panel_reminder([], 2 * reminders.GIB, now=_NOW) == 'large'
    assert reminders.panel_reminder([], None, now=_NOW + 1) == 'large'
    assert reminders.panel_reminder([], None, now=_NOW + reminders.CHECK_INTERVAL_S) is None
    assert reminders._load_state()['candidates'] == {'checked_at_epoch': _NOW, 'logical_bytes': 2 * reminders.GIB}


def _launch(
    cwd: Path,
    *,
    now: float,
    tokens: list[str] | None = None,
    schedule=None,
    stdout: StringIO | None = None,
    stdin: StringIO | None = None,
) -> StringIO:
    out = stdout if stdout is not None else _Tty()
    reminders.maybe_handle_storage_reminder(
        list(tokens or []),
        script_root=cwd,
        cwd=cwd,
        stdout=out,
        stdin=stdin if stdin is not None else _Tty(),
        schedule_fn=schedule if schedule is not None else (lambda **kwargs: _unexpected.append(kwargs) or True),
        now=now,
    )
    return out


def _state() -> dict:
    return json.loads(reminders.state_path().read_text(encoding='utf-8'))


def test_settings_fall_back_to_defaults_when_missing_unreadable_or_invalid(home: Path) -> None:
    assert reminders.load_settings() == _DEFAULTS

    home.mkdir(parents=True)
    reminders.settings_path().write_text('{not json', encoding='utf-8')
    assert reminders.load_settings() == _DEFAULTS

    for document in (
        {**_DEFAULTS, 'schema_version': 1, 'threshold_gb': 0},
        {**_DEFAULTS, 'schema_version': 1, 'keep_last': 1001},
        {**_DEFAULTS, 'schema_version': 2},
        dict(_DEFAULTS),
    ):
        reminders.settings_path().write_text(json.dumps(document), encoding='utf-8')
        assert reminders.load_settings() == _DEFAULTS


def test_save_settings_round_trips_an_exact_payload_with_owner_only_permissions(home: Path) -> None:
    payload = {'mode': 'count', 'retention_days': 0, 'keep_last': 5, 'auto_check': False, 'threshold_gb': 1000}

    reminders.save_settings(payload)

    assert reminders.load_settings() == payload
    document = json.loads(reminders.settings_path().read_text(encoding='utf-8'))
    assert document == {'schema_version': 1, **payload, 'snoozed_until_epoch': 0.0}
    if os.name == 'posix':
        assert stat.S_IMODE(reminders.settings_path().stat().st_mode) == 0o600


@pytest.mark.parametrize(
    ('change', 'code'),
    [
        ({'extra': 1}, 'invalid_storage_settings'),
        ({'mode': 'clear_all'}, 'invalid_history_mode'),
        ({'mode': 'manual'}, 'invalid_history_mode'),
        ({'mode': 'count'}, 'invalid_retention_days'),
        ({'retention_days': 0}, 'invalid_retention_days'),
        ({'retention_days': 3661}, 'invalid_retention_days'),
        ({'retention_days': 7.0}, 'invalid_retention_days'),
        ({'retention_days': True}, 'invalid_retention_days'),
        ({'keep_last': 0}, 'invalid_keep_last'),
        ({'keep_last': 1001}, 'invalid_keep_last'),
        ({'keep_last': '1'}, 'invalid_keep_last'),
        ({'auto_check': 1}, 'invalid_auto_check'),
        ({'auto_check': 'true'}, 'invalid_auto_check'),
        ({'threshold_gb': 0}, 'invalid_threshold_gb'),
        ({'threshold_gb': 1001}, 'invalid_threshold_gb'),
        ({'threshold_gb': 1.5}, 'invalid_threshold_gb'),
        ({'threshold_gb': True}, 'invalid_threshold_gb'),
        ({'threshold_gb': '1'}, 'invalid_threshold_gb'),
        ({'threshold_gb': None}, 'invalid_threshold_gb'),
    ],
)
def test_save_settings_rejects_anything_but_an_exact_ordinary_policy(home: Path, change: dict, code: str) -> None:
    with pytest.raises(ValueError, match=f'^{code}$'):
        reminders.save_settings({**_DEFAULTS, **change})
    assert not reminders.settings_path().exists()


def test_save_settings_requires_every_key_and_a_count_policy_with_zero_days(home: Path) -> None:
    incomplete = {key: value for key, value in _DEFAULTS.items() if key != 'keep_last'}
    with pytest.raises(ValueError, match='^invalid_storage_settings$'):
        reminders.save_settings(incomplete)

    reminders.save_settings({**_DEFAULTS, 'mode': 'count', 'retention_days': 0, 'keep_last': 1000})

    assert reminders.load_settings()['keep_last'] == 1000


def test_save_settings_keeps_an_active_snooze(home: Path) -> None:
    reminders.snooze(now=_NOW)

    reminders.save_settings({**_DEFAULTS, 'threshold_gb': 3})

    document = json.loads(reminders.settings_path().read_text(encoding='utf-8'))
    assert document['snoozed_until_epoch'] == _NOW + reminders.SNOOZE_DURATION_S
    assert document['threshold_gb'] == 3


def test_check_free_space_flags_only_filesystems_below_ten_percent(tmp_path: Path, monkeypatch) -> None:
    samples = {'exact': (10, 100), 'below': (999, 10_000), 'large-exact': (10**11, 10**12), 'healthy': (50, 100)}
    for name in samples:
        (tmp_path / name).mkdir()
    devices = itertools.count(1)
    monkeypatch.setattr(reminders, '_device_id', lambda path: next(devices))

    def usage(path: Path) -> _Usage:
        free, total = samples[path.name]
        return _Usage(free=free, total=total)

    monkeypatch.setattr(reminders, 'disk_usage', usage)

    result = reminders.check_free_space([tmp_path / name for name in samples])

    assert result == {'checked_roots': 4, 'min_free_ratio': pytest.approx(0.0999), 'low_count': 1}


def test_check_free_space_samples_each_filesystem_once_and_skips_unavailable_roots(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / 'same-disk').mkdir()
    seen: list[Path] = []
    devices = {tmp_path: 1, tmp_path / 'same-disk': 1, tmp_path.parent: 2}

    def device(path: Path) -> int:
        return devices[path]

    def usage(path: Path) -> _Usage:
        seen.append(path)
        return _Usage(free=999, total=10_000)

    monkeypatch.setattr(reminders, '_device_id', device)
    monkeypatch.setattr(reminders, 'disk_usage', usage)
    roots = [tmp_path, tmp_path / 'same-disk', tmp_path / 'missing' / 'deep', tmp_path.parent]

    result = reminders.check_free_space(roots)

    # A missing root is sampled through its nearest existing ancestor, here the first filesystem again.
    assert seen == [tmp_path, tmp_path.parent]
    assert result == {'checked_roots': 2, 'min_free_ratio': pytest.approx(0.0999), 'low_count': 2}

    def unavailable(path: Path) -> _Usage:
        raise OSError('unavailable')

    monkeypatch.setattr(reminders, 'disk_usage', unavailable)
    assert reminders.check_free_space(roots) == {'checked_roots': 0, 'min_free_ratio': None, 'low_count': 0}


def test_panel_reminder_compares_the_threshold_strictly_and_persists_only_numbers(home, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(reminders, 'disk_usage', lambda path: _Usage(free=900, total=1000))

    assert reminders.panel_reminder([tmp_path], reminders.GIB, now=_NOW) is None
    assert reminders.panel_reminder([tmp_path], reminders.GIB + 1, now=_NOW) == 'large'

    state_text = reminders.state_path().read_text(encoding='utf-8')
    state = json.loads(state_text)
    assert state['candidates'] == {'checked_at_epoch': _NOW, 'logical_bytes': reminders.GIB + 1}
    assert state['disk'] == {'checked_at_epoch': _NOW, 'checked_roots': 1, 'min_free_ratio': pytest.approx(0.9), 'low_count': 0}
    assert str(tmp_path) not in state_text

    reminders.save_settings({**_DEFAULTS, 'threshold_gb': 2})
    assert reminders.panel_reminder([tmp_path], 2 * reminders.GIB, now=_NOW) is None
    assert reminders.panel_reminder([tmp_path], 2 * reminders.GIB + 1, now=_NOW) == 'large'


def test_panel_reminder_reports_low_disk_before_large_candidates(home, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(reminders, 'disk_usage', lambda path: _Usage(free=99, total=1000))

    assert reminders.panel_reminder([tmp_path], 5 * reminders.GIB, now=_NOW) == 'low'
    assert _state()['disk']['low_count'] == 1


def test_panel_reminder_is_silenced_by_auto_check_off_and_by_snooze(home, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(reminders, 'disk_usage', lambda path: _Usage(free=1, total=100))
    reminders.save_settings({**_DEFAULTS, 'auto_check': False})

    assert reminders.panel_reminder([tmp_path], 9 * reminders.GIB, now=_NOW) is None
    assert reminders.panel_reminder([tmp_path], 0, now=_NOW) is None
    assert not reminders.state_path().exists()

    reminders.save_settings(dict(_DEFAULTS))
    assert reminders.panel_reminder([tmp_path], 0, now=_NOW) == 'low'
    reminders.snooze(now=_NOW + 1)

    snoozed_until = _NOW + 1 + reminders.SNOOZE_DURATION_S
    assert reminders.panel_reminder([tmp_path], 9 * reminders.GIB, now=snoozed_until - 1) is None
    assert reminders.panel_reminder([tmp_path], 0, now=snoozed_until) == 'low'


def test_cli_ignores_the_panel_summary_while_auto_check_is_off(home, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(reminders, 'disk_usage', lambda path: _Usage(free=900, total=1000))
    assert reminders.panel_reminder([tmp_path], 5 * reminders.GIB, now=_NOW) == 'large'
    scheduled: list[dict] = []
    schedule = lambda **kwargs: scheduled.append(kwargs) or True
    reminders.save_settings({**_DEFAULTS, 'auto_check': False})

    assert _launch(tmp_path, now=_NOW + 60, schedule=schedule).getvalue() == ''
    assert scheduled == []

    reminders.save_settings(dict(_DEFAULTS))
    output = _launch(tmp_path, now=_NOW + 120, schedule=schedule).getvalue()

    assert output == f'Storage reminder: 5.0 GiB of cleanup candidates (verified 2m ago) exceeds your 1 GiB threshold. {_REVIEW}\n'
    assert scheduled == []


def test_cli_reminder_only_runs_for_interactive_attach_starts(home, tmp_path, monkeypatch) -> None:
    scheduled: list[dict] = []
    schedule = lambda **kwargs: scheduled.append(kwargs) or True
    for stdin, stdout in ((StringIO(), _Tty()), (_Tty(), StringIO()), (StringIO(), StringIO())):
        _launch(tmp_path, now=_NOW, schedule=schedule, stdout=stdout, stdin=stdin)
        assert stdout.getvalue() == ''
    assert _launch(tmp_path, now=_NOW, tokens=['ping', 'ccbd'], schedule=schedule).getvalue() == ''

    monkeypatch.setenv('CCB_NO_ATTACH', '1')
    assert _launch(tmp_path, now=_NOW, schedule=schedule).getvalue() == ''
    assert scheduled == []


def test_cli_reminder_schedules_the_daily_check_for_the_launch_project(home, tmp_path, monkeypatch) -> None:
    scheduled: list[dict] = []
    schedule = lambda **kwargs: scheduled.append(kwargs) or True

    assert _launch(tmp_path, now=_NOW, schedule=schedule).getvalue() == ''
    assert scheduled == [{'script_root': tmp_path, 'project_root': tmp_path}]

    scheduled.clear()
    _launch(tmp_path, now=_NOW, tokens=['--project', 'repo'], schedule=schedule)
    assert scheduled == [{'script_root': tmp_path, 'project_root': tmp_path / 'repo'}]

    monkeypatch.setattr(reminders, '_device_id', lambda path: 1)
    monkeypatch.setattr(reminders, 'disk_usage', lambda path: _Usage(free=900, total=1000))
    reminders.run_background_storage_check(project_root=tmp_path, now=_NOW)
    scheduled.clear()
    assert _launch(tmp_path, now=_NOW + reminders.CHECK_INTERVAL_S - 1, schedule=schedule).getvalue() == ''
    assert scheduled == []
    _launch(tmp_path, now=_NOW + reminders.CHECK_INTERVAL_S, schedule=schedule)
    assert scheduled == [{'script_root': tmp_path, 'project_root': tmp_path}]


def test_cli_reminder_prints_low_disk_once_per_day_without_naming_paths(home, tmp_path, monkeypatch) -> None:
    cache = tmp_path / 'cache'
    for name in ('provider-cache', 'projects'):
        (cache / 'ccb' / name).mkdir(parents=True)
    monkeypatch.setenv('XDG_CACHE_HOME', str(cache))
    devices = itertools.count(1)
    monkeypatch.setattr(reminders, '_device_id', lambda path: next(devices))
    low_cache = cache / 'ccb' / 'provider-cache'
    monkeypatch.setattr(
        reminders,
        'disk_usage',
        lambda path: _Usage(free=3, total=100) if path == low_cache else _Usage(free=50, total=100),
    )
    reminders.run_background_storage_check(project_root=tmp_path, now=_NOW)

    first = _launch(tmp_path, now=_NOW + 60).getvalue()

    assert first == f'Low disk space: 3% free on 1 of 4 storage locations. {_REVIEW}\n'
    assert _launch(tmp_path, now=_NOW + 61).getvalue() == ''
    assert _state()['shown']['low'] == _NOW + 60
    assert str(tmp_path) not in reminders.state_path().read_text(encoding='utf-8')

    reminders.run_background_storage_check(project_root=tmp_path, now=_NOW + 25 * _HOUR)
    assert _launch(tmp_path, now=_NOW + 25 * _HOUR + 60).getvalue() == first


def test_cli_reminder_reports_verified_candidates_floored_never_rounded_up(home, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(reminders, 'disk_usage', lambda path: _Usage(free=900, total=1000))

    assert reminders.panel_reminder([tmp_path], int(1.96 * reminders.GIB), now=_NOW) == 'large'

    output = _launch(tmp_path, now=_NOW + 2 * _HOUR).getvalue()

    assert output == (
        f'Storage reminder: 1.9 GiB of cleanup candidates (verified 2h ago) exceeds your 1 GiB threshold. {_REVIEW}\n'
    )
    assert _launch(tmp_path, now=_NOW + 2 * _HOUR + 1).getvalue() == ''

    reminders.save_settings({**_DEFAULTS, 'threshold_gb': 2})
    reminders.run_background_storage_check(project_root=tmp_path, now=_NOW + 3 * _HOUR)
    assert _launch(tmp_path, now=_NOW + 3 * _HOUR + 1).getvalue() == ''


def test_cli_reminder_prints_low_disk_and_candidates_together_low_first(home, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(reminders, 'disk_usage', lambda path: _Usage(free=5, total=100))
    assert reminders.panel_reminder([tmp_path], 2 * reminders.GIB + 1, now=_NOW) == 'low'

    output = _launch(tmp_path, now=_NOW).getvalue()

    assert output == (
        f'Low disk space: 5% free on 1 of 1 storage locations. {_REVIEW}\n'
        f'Storage reminder: 2.0 GiB of cleanup candidates (verified just now) exceeds your 1 GiB threshold. {_REVIEW}\n'
    )
    assert _state()['shown'] == {'low': _NOW, 'large': _NOW}


def test_cli_reminder_claims_the_notice_before_printing_so_simultaneous_launches_dedupe(home, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(reminders, 'disk_usage', lambda path: _Usage(free=5, total=100))
    reminders.panel_reminder([tmp_path], 0, now=_NOW)

    _launch(tmp_path, now=_NOW + 60, stdout=_Closed())

    assert _state()['shown']['low'] == _NOW + 60
    assert _launch(tmp_path, now=_NOW + 61).getvalue() == ''


def test_cli_reminder_never_breaks_a_launch(home, tmp_path) -> None:
    def failing_schedule(**kwargs) -> bool:
        raise OSError('spawn failed')

    assert _launch(tmp_path, now=_NOW, schedule=failing_schedule).getvalue() == ''

    home.mkdir(parents=True)
    reminders.state_path().write_text('{not json', encoding='utf-8')
    assert _launch(tmp_path, now=_NOW, schedule=failing_schedule).getvalue() == ''


def test_schedule_spawns_one_detached_check_per_lock_window_on_a_fresh_home(home, tmp_path, monkeypatch) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        reminders.subprocess, 'Popen', lambda command, **kwargs: captured.update(command=list(command), **kwargs),
    )
    project = tmp_path / 'repo'
    assert not home.exists()

    assert reminders.schedule_background_storage_check(script_root=tmp_path, project_root=project) is True

    assert reminders.check_lock_path().exists()
    assert captured['command'] == [
        sys.executable, str(tmp_path / 'ccb.py'), reminders.BACKGROUND_STORAGE_CHECK_COMMAND,
    ]
    assert captured['cwd'] == str(project)
    assert captured['env']['CCB_STORAGE_CHECK_TOKEN'] == json.loads(reminders.check_lock_path().read_text())['token']
    assert 'CCB_STORAGE_CHECK_TOKEN' not in os.environ
    assert captured['stdin'] is subprocess.DEVNULL
    assert captured['stdout'] is subprocess.DEVNULL
    assert captured['stderr'] is subprocess.DEVNULL
    assert captured['start_new_session'] is True

    assert reminders.schedule_background_storage_check(script_root=tmp_path, project_root=project) is False

    expired = time.time() - reminders.CHECK_LOCK_TTL_S - 1
    os.utime(reminders.check_lock_path(), (expired, expired))
    assert reminders.schedule_background_storage_check(script_root=tmp_path, project_root=project) is True


def test_schedule_releases_its_lock_when_the_spawn_fails(home, tmp_path, monkeypatch) -> None:
    def failing_popen(command, **kwargs) -> None:
        raise OSError('spawn failed')

    monkeypatch.setattr(reminders.subprocess, 'Popen', failing_popen)

    assert reminders.schedule_background_storage_check(script_root=tmp_path, project_root=tmp_path) is False
    assert not reminders.check_lock_path().exists()


def test_background_check_command_releases_only_the_lock_it_owns(home, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(reminders, '_device_id', lambda path: 1)
    monkeypatch.setattr(reminders, 'disk_usage', lambda path: _Usage(free=1, total=1000))
    home.mkdir(parents=True)
    lock = reminders.check_lock_path()
    foreign = json.dumps({'pid': 1, 'token': 'other'})
    lock.write_text(foreign, encoding='utf-8')
    command = [reminders.BACKGROUND_STORAGE_CHECK_COMMAND]

    assert reminders.maybe_handle_background_storage_check_command(command, cwd=tmp_path) == 0

    disk = _state()['disk']
    assert {key: value for key, value in disk.items() if key != 'checked_at_epoch'} == {
        'checked_roots': 1, 'min_free_ratio': pytest.approx(0.001), 'low_count': 1,
    }
    assert disk['checked_at_epoch'] > 0
    assert _state()['candidates'] == {'checked_at_epoch': None, 'logical_bytes': 0}
    assert lock.read_text(encoding='utf-8') == foreign

    monkeypatch.setenv('CCB_STORAGE_CHECK_TOKEN', 'foreign')
    assert reminders.maybe_handle_background_storage_check_command(command, cwd=tmp_path) == 0
    assert lock.exists()

    monkeypatch.setenv('CCB_STORAGE_CHECK_TOKEN', 'other')
    assert reminders.maybe_handle_background_storage_check_command(command, cwd=tmp_path) == 0
    assert not lock.exists()
    assert reminders.maybe_handle_background_storage_check_command(['ping', 'ccbd'], cwd=tmp_path) is None


def test_cli_entrypoint_routes_the_background_check_and_reminds_before_a_rich_start(home, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(reminders, '_device_id', lambda path: 1)
    monkeypatch.setattr(reminders, 'disk_usage', lambda path: _Usage(free=1, total=1000))
    streams = dict(version='test', script_root=tmp_path, cwd=tmp_path, stderr=StringIO())

    assert entrypoint_runtime.run_cli_entrypoint(
        [reminders.BACKGROUND_STORAGE_CHECK_COMMAND], stdout=StringIO(), **streams,
    ) == 0
    assert _state()['disk']['low_count'] == 1

    monkeypatch.setattr(sys, 'stdin', _Tty())
    monkeypatch.setattr(entrypoint_runtime, '_dispatch_auto_rich_start', lambda *args, **kwargs: 23)
    output = _Tty()

    assert entrypoint_runtime.run_cli_entrypoint([], stdout=output, **streams) == 23

    assert output.getvalue().splitlines() == [
        f'Low disk space: 0% free on 1 of 1 storage locations. {_REVIEW}',
    ]


def test_invalidate_candidates_forgets_only_the_candidate_estimate(home, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(reminders, 'disk_usage', lambda path: _Usage(free=900, total=1000))
    reminders.panel_reminder([tmp_path], 5 * reminders.GIB, now=_NOW)
    disk = _state()['disk']

    reminders.invalidate_candidates()

    assert _state()['disk'] == disk
    assert _state()['candidates'] == {'checked_at_epoch': None, 'logical_bytes': 0}
    assert _launch(tmp_path, now=_NOW + 60).getvalue() == ''

    reminders.state_path().unlink()
    reminders.state_path().mkdir()
    reminders.invalidate_candidates()


def test_save_settings_invalidates_candidates_only_when_the_policy_changes(home, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(reminders, 'disk_usage', lambda path: _Usage(free=900, total=1000))
    reminders.panel_reminder([tmp_path], 5 * reminders.GIB, now=_NOW)
    fresh = {'checked_at_epoch': _NOW, 'logical_bytes': 5 * reminders.GIB}

    reminders.save_settings({**_DEFAULTS, 'threshold_gb': 2, 'auto_check': False})
    assert _state()['candidates'] == fresh

    reminders.save_settings({**_DEFAULTS, 'retention_days': 30})
    assert _state()['candidates'] == {'checked_at_epoch': None, 'logical_bytes': 0}
