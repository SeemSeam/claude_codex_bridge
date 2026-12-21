"""Storage reminders: per-user safe settings, a daily background free-space check and a
short reminder before an interactive start.

Nothing here opens a transcript or deletes anything. The background check only asks the
filesystem for free space; candidate sizes come from the storage panel, which passes the
logical bytes it verified, and they are reported exactly as that, never as reclaimable space.
Only numbers are printed or persisted: no disk path ever reaches the terminal or a state file.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import sys
import time
from shutil import disk_usage
from typing import Callable, TextIO

from cli.models import ParsedStartCommand
from cli.output import atomic_write_text
from cli.parser import CliParser, CliUsageError
from process_background import background_process_kwargs
from storage.locks import file_lock
from storage.paths import legacy_provider_projects_root, user_provider_cache_root
from terminal_runtime.ui_theme import theme_config_path


BACKGROUND_STORAGE_CHECK_COMMAND = '__check-storage'
CHECK_INTERVAL_S = 24 * 60 * 60
SNOOZE_DURATION_S = 24 * 60 * 60
CHECK_LOCK_TTL_S = 5 * 60
LOW_DISK_FREE_PERCENT = 10
GIB = 1024 ** 3
THRESHOLD_GB_MIN = 1
THRESHOLD_GB_MAX = 1000
POLICY_KEYS = ('mode', 'retention_days', 'keep_last')
SETTINGS_SCHEMA_VERSION = 1
STATE_SCHEMA_VERSION = 1
SETTING_KEYS = ('mode', 'retention_days', 'keep_last', 'auto_check', 'threshold_gb')
DEFAULT_SETTINGS = {'mode': 'age', 'retention_days': 7, 'keep_last': 1, 'auto_check': True, 'threshold_gb': 1}
_STORAGE_CHECK_TOKEN_ENV = 'CCB_STORAGE_CHECK_TOKEN'
_TRUTHY = {'1', 'true', 'yes', 'on'}


def settings_path() -> Path:
    return theme_config_path().parent / 'storage-reminders.json'


def state_path() -> Path:
    return theme_config_path().parent / 'storage-reminders.state.json'


def check_lock_path() -> Path:
    return theme_config_path().parent / 'storage-reminders.check.lock'


def load_settings() -> dict[str, object]:
    """The five reminder settings; a missing, unreadable or invalid file yields the defaults."""
    payload = _read_json(settings_path())
    if isinstance(payload, dict) and payload.get('schema_version') == SETTINGS_SCHEMA_VERSION:
        try:
            return _validated_settings({key: payload.get(key) for key in SETTING_KEYS})
        except ValueError:
            pass
    return dict(DEFAULT_SETTINGS)


def save_settings(payload: dict[str, object]) -> None:
    """Persist exactly the five settings, keeping an active snooze. Raises ``ValueError`` otherwise."""
    settings = _validated_settings(payload)
    previous = load_settings()
    _write_json(settings_path(), {
        'schema_version': SETTINGS_SCHEMA_VERSION,
        **settings,
        'snoozed_until_epoch': _snoozed_until(),
    })
    if any(settings[key] != previous[key] for key in POLICY_KEYS):
        invalidate_candidates()


def invalidate_candidates() -> None:
    """Forget the panel's candidate estimate once a pin, a cleanup or a policy change made it stale.

    Best effort: the caller's own result never depends on this bookkeeping.
    """
    try:
        _update_state(candidates={'checked_at_epoch': None, 'logical_bytes': 0})
    except OSError:
        pass


def snooze(*, now: float | None = None) -> None:
    """Hide every reminder for the next 24 hours."""
    _write_json(settings_path(), {
        'schema_version': SETTINGS_SCHEMA_VERSION,
        **load_settings(),
        'snoozed_until_epoch': _now(now) + SNOOZE_DURATION_S,
    })


def check_free_space(roots: list[Path]) -> dict[str, object]:
    """One free-space sample per distinct filesystem; nothing below the roots is opened."""
    ratios: list[float] = []
    devices: set[int] = set()
    low_count = 0
    for root in roots:
        path = _existing_ancestor(root)
        try:
            device = _device_id(path)
            if device in devices:
                continue
            devices.add(device)
            usage = disk_usage(path)
        except OSError:
            continue
        if usage.total <= 0:
            continue
        ratios.append(usage.free / usage.total)
        if usage.free * 100 < usage.total * LOW_DISK_FREE_PERCENT:
            low_count += 1
    return {
        'checked_roots': len(ratios),
        'min_free_ratio': min(ratios) if ratios else None,
        'low_count': low_count,
    }


def panel_reminder(roots: list[Path], logical_bytes: int | None, *, now: float | None = None) -> str | None:
    """Evaluate the storage panel's reminder and persist what it verified for later CLI launches.

    ``logical_bytes`` is the panel's verified candidate size; it is compared strictly with the
    threshold, and low disk space wins when both apply. ``auto_check`` off silences every reminder.
    """
    settings = load_settings()
    if settings['auto_check'] is not True:
        return None
    at = _now(now)
    if _snoozed_until() > at:
        return None
    disk = check_free_space(roots)
    if logical_bytes is None:
        # A disk inventory is not a candidate scan. Never refresh an old estimate's age.
        previous = _load_state()['candidates']
        size = previous['logical_bytes'] if _is_fresh(previous['checked_at_epoch'], at) else 0
        return _kind(disk['low_count'], size, settings['threshold_gb'])
    candidates = {'checked_at_epoch': at, 'logical_bytes': max(0, int(logical_bytes))}
    try:
        _update_state(disk={'checked_at_epoch': at, **disk}, candidates=candidates)
    except OSError:
        pass
    return _kind(disk['low_count'], candidates['logical_bytes'], settings['threshold_gb'])


def run_background_storage_check(*, project_root: Path, now: float | None = None) -> dict[str, object]:
    """The daily check: free space on the launch project, the CCB user cache and the home filesystem."""
    disk = {
        'checked_at_epoch': _now(now),
        **check_free_space([
            Path(project_root),
            user_provider_cache_root(),
            legacy_provider_projects_root(),
            Path.home(),
        ]),
    }
    _update_state(disk=disk)
    return disk


def schedule_background_storage_check(*, script_root: Path, project_root: Path) -> bool:
    """Spawn the detached daily check once per lock window; never waits for it."""
    lock_path = check_lock_path()
    token: str | None = None
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        token = _acquire_lock(lock_path)
        if token is None:
            return False
        _spawn_storage_check(script_root=script_root, project_root=project_root, token=token)
    except Exception:
        _release_owned_lock(lock_path, token)
        return False
    return True


def maybe_handle_background_storage_check_command(tokens: list[str], *, cwd: Path) -> int | None:
    """Run the detached check started by ``schedule_background_storage_check`` and release its lock."""
    if list(tokens[:1]) != [BACKGROUND_STORAGE_CHECK_COMMAND]:
        return None
    try:
        run_background_storage_check(project_root=cwd)
    except Exception:
        pass
    finally:
        _release_owned_lock(check_lock_path(), os.environ.get(_STORAGE_CHECK_TOKEN_ENV))
    return 0


def maybe_handle_storage_reminder(
    tokens: list[str],
    *,
    script_root: Path,
    cwd: Path,
    stdout: TextIO,
    stdin: object,
    schedule_fn: Callable[..., bool] | None = None,
    now: float | None = None,
) -> None:
    """Interactive start only: print a due reminder, or schedule the daily check when it is stale.

    The launch does not wait for the detached disk check.
    """
    try:
        _storage_reminder(
            tokens, script_root=script_root, cwd=cwd, stdout=stdout, stdin=stdin,
            schedule_fn=schedule_fn, now=now,
        )
    except Exception:
        pass


def _storage_reminder(
    tokens: list[str],
    *,
    script_root: Path,
    cwd: Path,
    stdout: TextIO,
    stdin: object,
    schedule_fn: Callable[..., bool] | None,
    now: float | None,
) -> None:
    if str(os.environ.get('CCB_NO_ATTACH') or '').strip().lower() in _TRUTHY:
        return
    if not _is_tty(stdin) or not _is_tty(stdout):
        return
    command = _start_command(tokens)
    if command is None:
        return
    settings = load_settings()
    if settings['auto_check'] is not True:
        return
    at = _now(now)
    if _snoozed_until() > at:
        return
    state = _load_state()
    if not _is_fresh(state['disk']['checked_at_epoch'], at):
        schedule = schedule_fn or schedule_background_storage_check
        try:
            schedule(script_root=script_root, project_root=_project_root(command.project, cwd))
        except Exception:
            pass
    # Claiming under the lock before printing is what dedupes simultaneous launches.
    lines = _claim_due_lines(state, settings, at)
    for _, line in lines:
        print(line, file=stdout)
    flush = getattr(stdout, 'flush', None)
    if callable(flush):
        flush()


def _due_lines(state: dict[str, object], settings: dict[str, object], at: float) -> list[tuple[str, str]]:
    disk = state['disk']
    candidates = state['candidates']
    shown = state['shown']
    threshold_gb = int(settings['threshold_gb'])
    logical_bytes = candidates['logical_bytes']
    lines: list[tuple[str, str]] = []
    if _is_fresh(disk['checked_at_epoch'], at) and disk['low_count'] and not _shown_recently(shown['low'], at):
        lines.append(('low', _low_line(disk)))
    if (
        _is_fresh(candidates['checked_at_epoch'], at)
        and logical_bytes > threshold_gb * GIB
        and not _shown_recently(shown['large'], at)
    ):
        lines.append(('large', _large_line(logical_bytes, threshold_gb, at - candidates['checked_at_epoch'])))
    return lines


def _claim_due_lines(state: dict[str, object], settings: dict[str, object], at: float) -> list[tuple[str, str]]:
    if not _due_lines(state, settings, at):
        return []
    claimed: list[tuple[str, str]] = []

    def mutate(current: dict[str, object]) -> None:
        lines = _due_lines(current, settings, at)
        shown = dict(current['shown'])
        for kind, _ in lines:
            shown[kind] = at
        current['shown'] = shown
        claimed.extend(lines)

    _write_state(mutate)
    return claimed


def _low_line(disk: dict[str, object]) -> str:
    free_percent = int(disk['min_free_ratio'] * 100)
    return (
        f'Low disk space: {free_percent}% free on {disk["low_count"]} of {disk["checked_roots"]} '
        'storage locations. Review storage: ccb config ui'
    )


def _large_line(logical_bytes: int, threshold_gb: int, age_s: float) -> str:
    # Floored, never rounded up: the reminder must not inflate what the panel verified.
    size = f'{logical_bytes * 10 // GIB / 10:.1f} GiB'
    if age_s < 60:
        age = 'just now'
    elif age_s < 3600:
        age = f'{int(age_s // 60)}m ago'
    else:
        age = f'{int(age_s // 3600)}h ago'
    return (
        f'Storage reminder: {size} of cleanup candidates (verified {age}) '
        f'exceeds your {threshold_gb} GiB threshold. Review storage: ccb config ui'
    )


def _validated_settings(payload: dict[str, object]) -> dict[str, object]:
    if not isinstance(payload, dict) or set(payload) != set(SETTING_KEYS):
        raise ValueError('invalid_storage_settings')
    if payload['mode'] not in ('age', 'count'):
        raise ValueError('invalid_history_mode')
    from .history_retention import HistoryPolicy

    HistoryPolicy(payload['mode'], payload['retention_days'], payload['keep_last'], 'all')
    if type(payload['auto_check']) is not bool:
        raise ValueError('invalid_auto_check')
    threshold_gb = payload['threshold_gb']
    if type(threshold_gb) is not int or not THRESHOLD_GB_MIN <= threshold_gb <= THRESHOLD_GB_MAX:
        raise ValueError('invalid_threshold_gb')
    return {key: payload[key] for key in SETTING_KEYS}


def _kind(low_count: object, logical_bytes: int, threshold_gb: object) -> str | None:
    if low_count:
        return 'low'
    if logical_bytes > threshold_gb * GIB:
        return 'large'
    return None


def _start_command(tokens: list[str]) -> ParsedStartCommand | None:
    try:
        command = CliParser().parse(list(tokens))
    except CliUsageError:
        return None
    return command if isinstance(command, ParsedStartCommand) else None


def _project_root(project: str | None, cwd: Path) -> Path:
    if not project:
        return Path(cwd)
    path = Path(project).expanduser()
    return path if path.is_absolute() else Path(cwd) / path


def _is_tty(stream: object) -> bool:
    isatty = getattr(stream, 'isatty', None)
    try:
        return callable(isatty) and bool(isatty())
    except Exception:
        return False


def _existing_ancestor(root: Path) -> Path:
    path = Path(root).expanduser()
    while not path.exists() and path.parent != path:
        path = path.parent
    return path


def _device_id(path: Path) -> int:
    return os.stat(path).st_dev


def _now(now: float | None) -> float:
    return time.time() if now is None else float(now)


def _is_fresh(checked_at_epoch: object, at: float) -> bool:
    return checked_at_epoch is not None and 0 <= at - checked_at_epoch < CHECK_INTERVAL_S


def _shown_recently(shown_at_epoch: object, at: float) -> bool:
    shown_at = float(shown_at_epoch or 0.0)
    return shown_at > 0.0 and at - shown_at < CHECK_INTERVAL_S


def _snoozed_until() -> float:
    payload = _read_json(settings_path())
    value = payload.get('snoozed_until_epoch') if isinstance(payload, dict) else None
    return _number(value) or 0.0


def _load_state() -> dict[str, object]:
    payload = _read_json(state_path())
    if not isinstance(payload, dict) or payload.get('schema_version') != STATE_SCHEMA_VERSION:
        payload = {}
    disk = _section(payload, 'disk')
    candidates = _section(payload, 'candidates')
    shown = _section(payload, 'shown')
    return {
        'schema_version': STATE_SCHEMA_VERSION,
        'disk': {
            'checked_at_epoch': _number(disk.get('checked_at_epoch')),
            'checked_roots': _count(disk.get('checked_roots')),
            'min_free_ratio': _number(disk.get('min_free_ratio')),
            'low_count': _count(disk.get('low_count')),
        },
        'candidates': {
            'checked_at_epoch': _number(candidates.get('checked_at_epoch')),
            'logical_bytes': _count(candidates.get('logical_bytes')),
        },
        'shown': {'low': _number(shown.get('low')), 'large': _number(shown.get('large'))},
    }


def _section(payload: dict[str, object], key: str) -> dict[str, object]:
    value = payload.get(key)
    return value if isinstance(value, dict) else {}


def _number(value: object) -> float | None:
    if type(value) in (int, float) and 0 <= value < 1e12:
        return float(value)
    return None


def _count(value: object) -> int:
    return value if type(value) is int and value >= 0 else 0


def _update_state(**sections: object) -> None:
    def mutate(state: dict[str, object]) -> None:
        state.update(sections)

    _write_state(mutate)


def _write_state(mutate: Callable[[dict[str, object]], None]) -> None:
    with file_lock(theme_config_path().parent / 'storage-reminders.state.lock'):
        state = _load_state()
        mutate(state)
        _write_json(state_path(), state)


def _read_json(path: Path) -> object | None:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > 8192:
            return None
        with path.open('rb') as stream:
            data = stream.read(8193)
        return json.loads(data) if len(data) <= 8192 else None
    except (OSError, ValueError, RecursionError):
        return None


def _write_json(path: Path, payload: dict[str, object]) -> None:
    atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True) + '\n')


def _acquire_lock(lock_path: Path) -> str | None:
    """Create the fixed spawn lock with a random owner token, or return ``None`` when held."""
    if not _clear_expired_lock(lock_path):
        return None
    token = secrets.token_hex(16)
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return None
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        handle.write(json.dumps({'pid': os.getpid(), 'token': token}))
    return token


def _clear_expired_lock(lock_path: Path) -> bool:
    try:
        lock_age = time.time() - lock_path.stat().st_mtime
    except OSError:
        return True
    if lock_age <= CHECK_LOCK_TTL_S:
        return False
    try:
        lock_path.unlink()
    except OSError:
        pass
    return True


def _release_owned_lock(lock_path: Path, token: object) -> None:
    """Unlink only the fixed lock file, and only when it still carries this process's token."""
    payload = _read_json(lock_path)
    if not isinstance(token, str) or not token or not isinstance(payload, dict):
        return
    if payload.get('token') != token:
        return
    try:
        lock_path.unlink()
    except OSError:
        pass


def _spawn_storage_check(*, script_root: Path, project_root: Path, token: str) -> None:
    env = dict(os.environ)
    env[_STORAGE_CHECK_TOKEN_ENV] = token
    subprocess.Popen(
        [sys.executable, str(Path(script_root) / 'ccb.py'), BACKGROUND_STORAGE_CHECK_COMMAND],
        cwd=str(project_root),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **background_process_kwargs(),
    )


__all__ = [
    'BACKGROUND_STORAGE_CHECK_COMMAND',
    'CHECK_INTERVAL_S',
    'DEFAULT_SETTINGS',
    'LOW_DISK_FREE_PERCENT',
    'SNOOZE_DURATION_S',
    'check_free_space',
    'check_lock_path',
    'invalidate_candidates',
    'load_settings',
    'maybe_handle_background_storage_check_command',
    'maybe_handle_storage_reminder',
    'panel_reminder',
    'run_background_storage_check',
    'save_settings',
    'schedule_background_storage_check',
    'settings_path',
    'snooze',
    'state_path',
]
