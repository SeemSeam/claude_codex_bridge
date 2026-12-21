"""Session tree rows and persistent transcript pins through the public HistoryManager."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re

import pytest

from cli.services.agent_history_cleanup import HistoryManager
from cli.services.history_pins import HISTORY_PINS_FILENAME
from cli.services.history_retention import HistoryPolicy
from test_agent_history_cleanup import (
    NOW,
    _assert_no_path_leak,
    _MutableClock,
    _write_codex_transcript,
    _write_json,
    _write_plain_at,
    build_trusted_codex_history_fixture,
)
from test_history_pi import _native_fixture

AGE_30 = HistoryPolicy('age', 30, 1, 'all')
MANUAL = HistoryPolicy('count', 0, 1, 'all')
CLEAR_ALL = HistoryPolicy('clear_all', 0, 0, 'all')
UNKNOWN_KEY = 'sess-' + 'f' * 32
_KEY_RE = re.compile(r'^sess-[0-9a-f]{32}$')
_FINGERPRINT_RE = re.compile(r'^fp-[0-9a-f]{32}$')
_ROW_FIELDS = frozenset({'key', 'fingerprint', 'provider', 'modified_at', 'size_bytes', 'latest', 'current', 'pinned',
                         'status', 'candidate_id'})
_VALID_STORE = {'schema_version': 1, 'record_type': 'ccb_history_pins', 'pins': {}}


def _at(offset: timedelta) -> str:
    return datetime.fromtimestamp((NOW + offset).timestamp(), tz=timezone.utc).isoformat().replace('+00:00', 'Z')


def _row(tree: dict, days: float, provider: str = 'codex') -> dict:
    modified = _at(-timedelta(days=days))
    return next(row for row in tree['sessions'] if row['provider'] == provider and row['modified_at'] == modified)


def _shape(row: dict) -> tuple:
    return (row['status'], row['latest'], row['current'], row['pinned'], row['candidate_id'] is not None)


def _tree(root: Path, policy: HistoryPolicy = AGE_30, **kwargs) -> dict:
    return HistoryManager(root, clock=_MutableClock(NOW), **kwargs).tree_preview('agent1', policy)


def _store(fx: dict) -> Path:
    return fx['layout'].ccb_dir / HISTORY_PINS_FILENAME


def test_tree_preview_lists_every_transcript_with_stable_opaque_rows(tmp_path: Path) -> None:
    root = tmp_path / 'tree'
    fx = build_trusted_codex_history_fixture(root, with_second_old=True)
    manager = HistoryManager(root, clock=_MutableClock(NOW))

    tree = manager.tree_preview('agent1', AGE_30)
    assert set(tree) == {'preview_id', 'has_more', 'sessions'}
    assert tree['has_more'] is False
    assert [_shape(row) for row in tree['sessions']] == [
        ('retained', True, False, False, False),  # 3d: latest by activity
        ('eligible', False, False, False, True),  # 45d
        ('protected', False, True, False, False),  # 110d: bound (current) conversation
        ('eligible', False, False, False, True),  # 120d
    ]
    assert all(set(row) == _ROW_FIELDS for row in tree['sessions'])
    assert _row(tree, 120)['size_bytes'] == fx['old_primary'].stat().st_size
    keys = [row['key'] for row in tree['sessions']]
    assert all(_KEY_RE.fullmatch(key) for key in keys) and len(set(keys)) == 4
    _assert_no_path_leak(tree, root, 'rollout-old-primary', 'sensitive-history-body', 'sid-old-primary', 'sid-bound')

    # Keys and fingerprints are stable across reviews and manager instances.
    again = HistoryManager(root, clock=_MutableClock(NOW)).tree_preview('agent1', AGE_30)
    assert [(r['key'], r['fingerprint']) for r in again['sessions']] == [(r['key'], r['fingerprint']) for r in tree['sessions']]
    assert again['preview_id'] != tree['preview_id']
    assert all(_FINGERPRINT_RE.fullmatch(row['fingerprint']) for row in again['sessions'])

    # clear_all keeps its batch limit through the tree as well.
    with pytest.raises(RuntimeError, match='history_clear_limit'):
        _tree(root, CLEAR_ALL, max_candidates=1)

    # A tree review is a one-time preview: only the selected candidate is deleted.
    result = manager.cleanup(tree['preview_id'], [_row(tree, 120)['candidate_id']])
    assert (result['deleted_count'], result['deleted_bytes']) == (1, _row(tree, 120)['size_bytes'])
    assert not fx['old_primary'].exists()
    assert fx['old_secondary'].exists() and fx['bound'].exists() and fx['recent'].exists()
    with pytest.raises(RuntimeError, match='preview_not_found'):
        manager.cleanup(tree['preview_id'], [_row(tree, 120)['candidate_id']])

    # A tree review supersedes an older legacy preview of the same agent, and count=1 keeps latest and current.
    legacy = manager.preview('agent1', 30)
    assert [_shape(row) for row in manager.tree_preview('agent1', MANUAL)['sessions']] == [
        ('retained', True, False, False, False), ('eligible', False, False, False, True), ('protected', False, True, False, False),
    ]
    with pytest.raises(RuntimeError, match='preview_not_found'):
        manager.cleanup(legacy['preview_id'], [item['id'] for item in legacy['candidates']])
    keep_two = manager.tree_preview('agent1', HistoryPolicy('count', 0, 2, 'all'))
    assert _shape(_row(keep_two, 45)) == ('retained', False, False, False, False)


def test_pin_survives_restart_and_blocks_legacy_cleanup_clear_all_and_stale_previews(tmp_path: Path) -> None:
    root = tmp_path / 'pins'
    fx = build_trusted_codex_history_fixture(root, with_second_old=True)
    manager = HistoryManager(root, clock=_MutableClock(NOW))
    key = _row(manager.tree_preview('agent1', AGE_30), 120)['key']

    # 1. Pinned: every deletion path of a fresh manager skips the transcript.
    manager.set_tree_pin('agent1', key, True)
    tree = _tree(root)
    assert [_shape(row) for row in tree['sessions']] == [
        ('retained', True, False, False, False), ('eligible', False, False, False, True),
        ('protected', False, True, False, False), ('pinned', False, False, True, False),
    ]
    assert json.loads(_store(fx).read_text(encoding='utf-8')) == {
        'schema_version': 1, 'record_type': 'ccb_history_pins', 'pins': {'agent1': [key]},
    }
    _assert_no_path_leak(json.loads(_store(fx).read_text(encoding='utf-8')), root, 'rollout', 'sid-old', fx['identity'].project_id)
    restarted = HistoryManager(root, clock=_MutableClock(NOW))
    summary = next(row for row in restarted.scan()['agents'] if row['agent'] == 'agent1')
    assert summary['windows']['30']['candidate_bytes'] == fx['old_secondary'].stat().st_size
    legacy = restarted.preview('agent1', 30)
    assert [item['size_bytes'] for item in legacy['candidates']] == [fx['old_secondary'].stat().st_size]
    clear = restarted.preview('agent1', 0, mode='clear_all', keep_last=0)
    assert {item['size_bytes'] for item in clear['candidates']} == {
        fx['old_secondary'].stat().st_size, fx['recent'].stat().st_size,
    }
    result = restarted.cleanup(clear['preview_id'], [item['id'] for item in clear['candidates']], confirm_clear_all=True)
    assert result['deleted_count'] == 2
    assert fx['old_primary'].exists() and fx['bound'].exists()
    assert not fx['old_secondary'].exists() and not fx['recent'].exists()

    # 2. Pinning a previewed candidate before cleanup is drift: nothing at all is deleted.
    drift = tmp_path / 'drift-pin'
    fx_drift = build_trusted_codex_history_fixture(drift, with_second_old=True)
    managers = [HistoryManager(drift, clock=_MutableClock(NOW)) for _ in range(2)]
    reviews = [item.tree_preview('agent1', AGE_30) for item in managers]
    managers[0].set_tree_pin('agent1', _row(reviews[0], 45)['key'], True)
    with pytest.raises(RuntimeError, match='candidate_modified_or_missing|preview_preflight_changed'):
        managers[0].cleanup(reviews[0]['preview_id'], [_row(reviews[0], 45)['candidate_id']])
    with pytest.raises(RuntimeError, match='preview_preflight_changed'):
        managers[1].cleanup(reviews[1]['preview_id'], [_row(reviews[1], 120)['candidate_id']])
    assert fx_drift['old_primary'].exists() and fx_drift['old_secondary'].exists()

    # 3. Unpinning is drift for an earlier preview too, then the transcript is deletable again.
    root_unpin = tmp_path / 'drift-unpin'
    fx_unpin = build_trusted_codex_history_fixture(root_unpin, with_second_old=True)
    manager_unpin = HistoryManager(root_unpin, clock=_MutableClock(NOW))
    key_unpin = _row(manager_unpin.tree_preview('agent1', AGE_30), 120)['key']
    manager_unpin.set_tree_pin('agent1', key_unpin, True)
    legacy_unpin = manager_unpin.preview('agent1', 30)
    manager_unpin.set_tree_pin('agent1', key_unpin, False)
    with pytest.raises(RuntimeError, match='preview_preflight_changed'):
        manager_unpin.cleanup(legacy_unpin['preview_id'], [item['id'] for item in legacy_unpin['candidates']])
    assert fx_unpin['old_secondary'].exists()
    un_pinned = _tree(root_unpin)
    assert _shape(_row(un_pinned, 120)) == ('eligible', False, False, False, True)
    assert json.loads(_store(fx_unpin).read_text(encoding='utf-8')) == _VALID_STORE

    # 4. Removing the store from disk cannot re-expose a pinned transcript through an earlier preview.
    root_removed = tmp_path / 'drift-removed'
    fx_removed = build_trusted_codex_history_fixture(root_removed, with_second_old=True)
    manager_removed = HistoryManager(root_removed, clock=_MutableClock(NOW))
    key_removed = _row(manager_removed.tree_preview('agent1', AGE_30), 120)['key']
    manager_removed.set_tree_pin('agent1', key_removed, True)
    legacy_removed = manager_removed.preview('agent1', 30)
    _store(fx_removed).unlink()
    with pytest.raises(RuntimeError, match='preview_preflight_changed'):
        manager_removed.cleanup(legacy_removed['preview_id'], [item['id'] for item in legacy_removed['candidates']])
    assert fx_removed['old_secondary'].exists() and fx_removed['old_primary'].exists()


def test_tree_marks_over_batch_unverified_and_hardlinked_rows_as_skipped(tmp_path: Path) -> None:
    root = tmp_path / 'rows'
    fx = build_trusted_codex_history_fixture(root, with_second_old=True)
    sessions: Path = fx['sessions_root']
    _write_codex_transcript(sessions / '2026/04/29/rollout-old-third.jsonl', session_id='sid-old-third', cwd=root, age_days=95)
    _write_codex_transcript(sessions / '2026/05/09/rollout-old-fourth.jsonl', session_id='sid-old-fourth', cwd=root, age_days=85)
    # A second hard link protects a transcript without changing its content.
    os.link(fx['old_secondary'], tmp_path / 'external-hardlink.jsonl')
    # OMP journals of the same agent have no control binding and cannot be verified.
    omp = fx['layout'].agent_provider_state_dir('agent1', 'omp') / 'sessions'
    _write_plain_at(omp / '2026-01-01_omp-old.jsonl', age_days=200, text='{}\n')
    _write_plain_at(omp / '2025-12-01_omp-older.jsonl', age_days=300, text='{}\n')

    manager = HistoryManager(root, clock=_MutableClock(NOW), max_candidates=1)
    tree = manager.tree_preview('agent1', AGE_30)
    assert tree['has_more'] is True
    assert [(_shape(row), row['provider']) for row in tree['sessions']] == [
        (('retained', True, False, False, False), 'codex'),  # 3d
        (('protected', False, False, False, False), 'codex'),  # 45d hard-linked
        (('limit', False, False, False, False), 'codex'),  # 85d beyond the batch
        (('limit', False, False, False, False), 'codex'),  # 95d
        (('protected', False, True, False, False), 'codex'),  # 110d bound
        (('eligible', False, False, False, True), 'codex'),  # 120d, oldest candidate first
        (('unverified', False, False, False, False), 'omp'),  # 200d
        (('unverified', False, False, False, False), 'omp'),  # 300d
    ]
    assert all(set(row) == _ROW_FIELDS for row in tree['sessions'])
    fingerprints = [row['fingerprint'] for row in tree['sessions']]
    assert all(_FINGERPRINT_RE.fullmatch(item) for item in fingerprints) and len(set(fingerprints)) == 8
    _assert_no_path_leak(tree, root, 'rollout-old-primary', 'sid-old-primary', 'omp-older')

    # An unverified journal can be pinned but never becomes a candidate.
    manager.set_tree_pin('agent1', _row(tree, 300, 'omp')['key'], True)
    omp_rows = [row for row in _tree(root)['sessions'] if row['provider'] == 'omp']
    assert [_shape(row) for row in omp_rows] == [
        ('unverified', False, False, False, False), ('pinned', False, False, True, False),
    ]

    final = manager.tree_preview('agent1', AGE_30)
    assert manager.cleanup(final['preview_id'], [_row(final, 120)['candidate_id']])['deleted_count'] == 1
    assert not fx['old_primary'].exists()
    assert all(path.exists() for path in (fx['old_secondary'], fx['bound'], fx['recent'], omp / '2025-12-01_omp-older.jsonl'))


def test_modified_at_reports_conversation_activity_and_fingerprint_tracks_the_file(tmp_path: Path) -> None:
    root = tmp_path / 'activity'
    fx = build_trusted_codex_history_fixture(root)
    event = {'type': 'event_msg', 'timestamp': (NOW - timedelta(days=100)).isoformat(),
             'payload': {'type': 'user_message', 'message': 'hello'}}
    _write_codex_transcript(fx['old_primary'], session_id='sid-old-primary', cwd=root, age_days=120, body_lines=(json.dumps(event),))
    # A newer mtime alone must not displace the last verified user message.
    recent = {**event, 'timestamp': (NOW - timedelta(days=3)).isoformat()}
    _write_codex_transcript(fx['recent'], session_id='sid-recent', cwd=root, age_days=3, body_lines=(json.dumps(recent),))
    manager = HistoryManager(root, clock=_MutableClock(NOW))

    # modified_at is the conversation activity (100d), not the file mtime (120d).
    before = _row(manager.tree_preview('agent1', AGE_30), 100)
    assert _shape(before) == ('eligible', False, False, False, True)
    assert _at(-timedelta(days=120)) not in {row['modified_at'] for row in manager.tree_preview('agent1', AGE_30)['sessions']}

    # Same size and mtime but rewritten content: the key survives, the fingerprint does not.
    path: Path = fx['old_primary']
    stat_before = path.stat()
    swap = path.with_name('swap.tmp')
    swap.write_bytes(path.read_bytes().replace(b'"hello"', b'"olleh"'))
    os.utime(swap, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns))
    swap.replace(path)
    after = _row(manager.tree_preview('agent1', AGE_30), 100)
    assert after['key'] == before['key']
    assert after['fingerprint'] != before['fingerprint']
    assert after['modified_at'] == before['modified_at'] and after['size_bytes'] == before['size_bytes']

    # A pin set before the rewrite still protects the rewritten transcript.
    manager.set_tree_pin('agent1', before['key'], True)
    assert _shape(_row(_tree(root), 100)) == ('pinned', False, False, True, False)


def test_set_tree_pin_validates_key_in_project_and_fails_closed(tmp_path: Path) -> None:
    root = tmp_path / 'validate'
    fx = build_trusted_codex_history_fixture(root, with_second_old=True)
    layout = fx['layout']
    manager = HistoryManager(root, clock=_MutableClock(NOW))
    key = _row(manager.tree_preview('agent1', AGE_30), 120)['key']

    # Malformed input is rejected before the lock file or the store exists.
    for bad_key in ('', 'cand-abc', key.upper(), key[:-1], None, 5):
        with pytest.raises(ValueError, match='invalid_session_key'):
            manager.set_tree_pin('agent1', bad_key, True)
    with pytest.raises(ValueError, match='invalid_pin_flag'):
        manager.set_tree_pin('agent1', key, 1)
    for bad_agent in ('', 'all', '../escape', None):
        with pytest.raises(ValueError, match='invalid_agent'):
            manager.set_tree_pin(bad_agent, key, True)
    assert not _store(fx).exists()
    assert not (layout.ccbd_dir / 'startup.lock').exists()

    # A well-formed key that this project never issued is unknown here.
    with pytest.raises(ValueError, match='unknown_session_key'):
        manager.set_tree_pin('agent1', UNKNOWN_KEY, True)
    other = tmp_path / 'other'
    build_trusted_codex_history_fixture(other, with_second_old=True)
    foreign = _row(_tree(other), 120)['key']
    assert foreign != key
    with pytest.raises(ValueError, match='unknown_session_key'):
        manager.set_tree_pin('agent1', foreign, True)
    with pytest.raises(ValueError, match='unknown_agent'):
        manager.set_tree_pin('nonexistent', key, True)
    assert not _store(fx).exists()

    # An active agent blocks the pin before the lock file exists.
    root_active = tmp_path / 'active'
    fx_active = build_trusted_codex_history_fixture(root_active, with_second_old=True)
    _write_json(
        fx_active['layout'].agent_runtime_path('agent1'),
        {'desired_state': 'mounted', 'pane_state': 'alive', 'state': 'idle'},
    )
    with pytest.raises(RuntimeError, match='agent_active'):
        HistoryManager(root_active, clock=_MutableClock(NOW)).set_tree_pin('agent1', UNKNOWN_KEY, True)
    assert not _store(fx_active).exists()
    assert not (fx_active['layout'].ccbd_dir / 'startup.lock').exists()


def test_pin_store_keeps_other_agents_and_drops_pins_of_vanished_transcripts(tmp_path: Path) -> None:
    root = tmp_path / 'prune'
    fx = build_trusted_codex_history_fixture(root, with_second_old=True)
    build_trusted_codex_history_fixture(root, agent='agent2')
    manager = HistoryManager(root, clock=_MutableClock(NOW))
    tree = manager.tree_preview('agent1', AGE_30)
    key_old, key_recent = _row(tree, 120)['key'], _row(tree, 45)['key']
    key_other = _row(manager.tree_preview('agent2', AGE_30), 120)['key']

    manager.set_tree_pin('agent1', key_old, True)
    manager.set_tree_pin('agent2', key_other, True)
    assert json.loads(_store(fx).read_text(encoding='utf-8'))['pins'] == {'agent1': [key_old], 'agent2': [key_other]}

    # Writing agent1 drops only its own pins whose transcript no longer exists.
    fx['old_primary'].unlink()
    manager.set_tree_pin('agent1', key_recent, True)
    assert json.loads(_store(fx).read_text(encoding='utf-8'))['pins'] == {'agent1': [key_recent], 'agent2': [key_other]}
    assert HistoryManager(root, clock=_MutableClock(NOW)).preview('agent2', 30)['candidates'] == []

    # Unpinning the last pin of an agent removes it from the store; agent2 stays.
    manager.set_tree_pin('agent1', key_recent, False)
    assert json.loads(_store(fx).read_text(encoding='utf-8'))['pins'] == {'agent2': [key_other]}


def test_pin_relabels_latest_and_current_rows_without_clearing_their_flags(tmp_path: Path) -> None:
    root = tmp_path / 'flags'
    build_trusted_codex_history_fixture(root)
    manager = HistoryManager(root, clock=_MutableClock(NOW))
    tree = manager.tree_preview('agent1', AGE_30)
    manager.set_tree_pin('agent1', _row(tree, 3)['key'], True)
    manager.set_tree_pin('agent1', _row(tree, 110)['key'], True)
    rows = {row['modified_at']: row for row in manager.tree_preview('agent1', MANUAL)['sessions']}
    assert _shape(rows[_at(-timedelta(days=3))]) == ('pinned', True, False, True, False)
    assert _shape(rows[_at(-timedelta(days=110))]) == ('pinned', False, True, True, False)
    assert _shape(rows[_at(-timedelta(days=120))]) == ('eligible', False, False, False, True)


@pytest.mark.parametrize('provider', ['pi', 'omp'])
def test_tree_marks_the_native_bound_journal_current(tmp_path: Path, provider: str) -> None:
    fx = _native_fixture(tmp_path, provider)
    tree = fx['manager'].tree_preview('agent1', HistoryPolicy('age', 7, 1, 'all'))
    minute = timedelta(minutes=1)  # the fixture's journals end a minute after their header
    rows = [row for row in tree['sessions'] if row['provider'] == provider]
    assert [(_shape(row), row['modified_at']) for row in rows] == [
        (('retained', True, False, False, False), _at(-timedelta(days=2) + minute)),
        (('eligible', False, False, False, True), _at(-timedelta(days=60) + minute)),
        (('protected', False, True, False, False), _at(-timedelta(days=110) + minute)),
    ]
    # The Codex control of the same agent keeps its own current marker.
    assert _shape(_row(tree, 110)) == ('protected', False, True, False, False)


@pytest.mark.parametrize(
    'payload',
    [
        '{bad',
        '[]',
        json.dumps({'schema_version': 1, 'record_type': 'other', 'pins': {}}),
        json.dumps({'schema_version': 2, 'record_type': 'ccb_history_pins', 'pins': {}}),
        json.dumps({**_VALID_STORE, 'schema_version': True}),
        json.dumps({'schema_version': 1, 'record_type': 'ccb_history_pins', 'pins': []}),
        json.dumps({**_VALID_STORE, 'extra': 1}),
        json.dumps({**_VALID_STORE, 'pins': {'agent1': 'sess-' + 'a' * 32}}),
        json.dumps({**_VALID_STORE, 'pins': {'agent1': []}}),
        json.dumps({**_VALID_STORE, 'pins': {'agent1': ['sess-xyz']}}),
        json.dumps({**_VALID_STORE, 'pins': {'agent1': [UNKNOWN_KEY, UNKNOWN_KEY]}}),
        json.dumps({**_VALID_STORE, 'pins': {'Agent1': [UNKNOWN_KEY]}}),
        json.dumps({**_VALID_STORE, 'pins': {'../agent': [UNKNOWN_KEY]}}),
    ],
)
def test_corrupt_pin_store_fails_closed_for_every_history_operation(tmp_path: Path, payload: str) -> None:
    root = tmp_path / 'corrupt'
    fx = build_trusted_codex_history_fixture(root, with_second_old=True)
    _store(fx).write_text(payload, encoding='utf-8')
    manager = HistoryManager(root, clock=_MutableClock(NOW))

    with pytest.raises(RuntimeError, match='history_pins_corrupt'):
        manager.scan()
    with pytest.raises(RuntimeError, match='history_pins_corrupt'):
        manager.tree_preview('agent1', AGE_30)
    with pytest.raises(RuntimeError, match='history_pins_corrupt'):
        manager.preview('agent1', 30)
    with pytest.raises(RuntimeError, match='history_pins_corrupt'):
        manager.set_tree_pin('agent1', UNKNOWN_KEY, True)
    assert _store(fx).read_text(encoding='utf-8') == payload
    assert fx['old_primary'].exists()


def test_symlinked_or_hardlinked_pin_store_fails_closed(tmp_path: Path) -> None:
    root = tmp_path / 'links'
    fx = build_trusted_codex_history_fixture(root)
    store = _store(fx)
    outside = _write_json(tmp_path / 'outside-pins.json', _VALID_STORE)
    os.symlink(outside, store)
    manager = HistoryManager(root, clock=_MutableClock(NOW))
    for call in (lambda: manager.tree_preview('agent1', AGE_30), lambda: manager.set_tree_pin('agent1', UNKNOWN_KEY, True)):
        with pytest.raises(RuntimeError, match='symlink_detected'):
            call()
    assert store.is_symlink() and json.loads(outside.read_text(encoding='utf-8')) == _VALID_STORE

    store.unlink()
    key = _row(manager.tree_preview('agent1', AGE_30), 120)['key']
    manager.set_tree_pin('agent1', key, True)
    os.link(store, tmp_path / 'alias.json')
    with pytest.raises(RuntimeError, match='history_pins_corrupt'):
        manager.tree_preview('agent1', AGE_30)
