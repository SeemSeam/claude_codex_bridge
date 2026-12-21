from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path

import pytest

from cli.services.agent_history_guards import TranscriptRecord, _stat_version
from cli.services.history_activity import codex_activity_ns

NOW = datetime(2026, 8, 2, 12, 0, 0, tzinfo=timezone.utc)
SECRET = 'sensitive-history-body'
STAMP = (NOW - timedelta(days=3)).isoformat()


def _at(age_days: float) -> int:
    return int((NOW - timedelta(days=age_days)).timestamp() * 1_000_000_000)


def _record(path: Path) -> TranscriptRecord:
    st = os.lstat(path)
    return TranscriptRecord(
        agent='agent1',
        provider='codex',
        path=path,
        rel_path=f'codex/{path.name}',
        size_bytes=int(st.st_size),
        mtime=float(st.st_mtime),
        version=_stat_version(st),
    )


def _write(
    path: Path,
    lines: tuple[object, ...],
    *,
    mtime_days: float = 1.0,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = '\n'.join(line if isinstance(line, str) else json.dumps(line) for line in lines) + '\n'
    path.write_text(body, encoding='utf-8')
    stamp = (NOW - timedelta(days=mtime_days)).timestamp()
    os.utime(path, (stamp, stamp))
    return path


def _meta(session_id: str = 'sid') -> dict[str, object]:
    return {'type': 'session_meta', 'payload': {'id': session_id, 'cwd': '/tmp'}}


def _event(activity_days: float, **overrides: object) -> dict[str, object]:
    entry: dict[str, object] = {
        'timestamp': (NOW - timedelta(days=activity_days)).isoformat(),
        'type': 'event_msg',
        'payload': {'type': 'user_message', 'message': SECRET},
    }
    entry.update(overrides)
    return entry


def test_touched_old_transcript_keeps_its_last_conversation_time(tmp_path: Path) -> None:
    touched = _write(tmp_path / 'rollout-touched.jsonl', (_meta('a'), _event(120)), mtime_days=0.1)
    recent = _write(tmp_path / 'rollout-recent.jsonl', (_meta('b'), _event(2)), mtime_days=30)

    result = codex_activity_ns([_record(touched), _record(recent)])

    assert result[touched] == _at(120)
    assert result[recent] == _at(2)
    assert result[touched] < result[recent]


def test_activity_is_latest_conversation_event_and_never_below_header(tmp_path: Path) -> None:
    path = _write(
        tmp_path / 'rollout-multi.jsonl',
        (
            {**_meta('a'), 'timestamp': (NOW - timedelta(days=50)).isoformat()},
            _event(40, type='response_item', payload={'type': 'message', 'role': 'user', 'content': [
                {'type': 'input_text', 'text': SECRET}]}),
            {'timestamp': (NOW - timedelta(days=20)).isoformat(), 'type': 'event_msg',
             'payload': {'type': 'token_count', 'info': {'total': 5}}},
            _event(10, type='event_msg', payload={'type': 'agent_message', 'message': SECRET}),
        ),
        mtime_days=200,
    )

    assert codex_activity_ns([_record(path)]) == {path: _at(10)}


@pytest.mark.parametrize(
    'housekeeping',
    [
        {'timestamp': STAMP, 'type': 'turn_context', 'payload': {'cwd': '/tmp', 'model': 'm'}},
        {'timestamp': STAMP, 'type': 'event_msg', 'payload': {'type': 'token_count'}},
        {'timestamp': STAMP, 'type': 'response_item',
         'payload': {'type': 'message', 'role': 'developer', 'content': [{'type': 'input_text', 'text': 'x'}]}},
        {'timestamp': STAMP, 'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': []}},
    ],
)
def test_header_only_or_housekeeping_only_rollouts_are_inactive(
    tmp_path: Path, housekeeping: dict[str, object],
) -> None:
    inactive: set[Path] = set()
    empty = _write(tmp_path / 'rollout-empty.jsonl', (_meta('e'),), mtime_days=0.5)
    house = _write(tmp_path / 'rollout-house.jsonl', (_meta('h'), housekeeping), mtime_days=0.5)
    real = _write(tmp_path / 'rollout-real.jsonl', (_meta('r'), _event(5)), mtime_days=90)

    result = codex_activity_ns([_record(empty), _record(house), _record(real)], inactive=inactive)

    assert inactive == {empty, house}
    # Unknown mtime touches do not promote placeholders above real conversations.
    assert result[empty] == _at(0.5)
    assert result[house] == _at(3)
    assert result[real] == _at(5)
    assert codex_activity_ns([_record(real)], inactive=inactive) == {real: _at(5)}
    assert inactive == {empty, house}


def test_legacy_bodies_fall_back_conservatively_to_mtime(tmp_path: Path) -> None:
    inactive: set[Path] = set()
    untimed = _write(tmp_path / 'rollout-untimed.jsonl', (_meta('a'), {'type': 'message', 'text': SECRET}), mtime_days=5)
    non_json = _write(tmp_path / 'rollout-legacy.jsonl', (_meta('b'), SECRET), mtime_days=6)
    unknown_event = _write(tmp_path / 'rollout-unknown.jsonl', (_meta('c'), _event(1, payload={'type': 'future_event'})), mtime_days=7)
    torn = _write(tmp_path / 'rollout-torn.jsonl', (_meta('d'), _event(1), '{"type":"event_msg","payl'), mtime_days=8)

    result = codex_activity_ns([_record(untimed), _record(non_json), _record(unknown_event), _record(torn)], inactive=inactive)

    assert inactive == set()
    assert result[untimed] == _at(5)
    assert result[non_json] == _at(6)
    # A torn tail must not lower known activity to an older file timestamp.
    assert result[unknown_event] == _at(1)
    assert result[torn] == _at(1)
    assert SECRET not in json.dumps([str(sorted(result))])


def test_event_timestamp_newer_than_mtime_counts_as_activity(tmp_path: Path) -> None:
    future = _write(tmp_path / 'rollout-future.jsonl', (_meta('a'), _event(1)), mtime_days=300)

    assert codex_activity_ns([_record(future)]) == {future: _at(1)}


@pytest.mark.parametrize(
    'bad',
    [
        None,
        '',
        1700000000,
        '2026-07-30',
        '2026-07-30T12:00:00',
        '2026-13-40T12:00:00Z',
        '2026-07-30T12:00:00+99:00',
        '9999-12-31T23:59:59-23:00',
        'yesterday',
    ],
)
def test_invalid_conversation_timestamp_fails_closed(tmp_path: Path, bad: object) -> None:
    path = _write(tmp_path / 'rollout-bad.jsonl', (_meta('a'), {'type': 'event_msg', 'timestamp': bad,
                                                               'payload': {'type': 'user_message', 'message': SECRET}}))

    with pytest.raises(RuntimeError, match='codex_lineage_unverifiable') as caught:
        codex_activity_ns([_record(path)])
    assert SECRET not in str(caught.value)


@pytest.mark.parametrize(
    'lines',
    [
        ('{"type":"message","text":"no-header"}',),
        ('{"type":"turn_context","payload":{}}', _event(1)),
        ('', _event(1)),
        ('not json at all',),
    ],
)
def test_missing_or_invalid_session_meta_header_fails_closed(tmp_path: Path, lines: tuple[object, ...]) -> None:
    path = _write(tmp_path / 'rollout-nohdr.jsonl', lines)

    with pytest.raises(RuntimeError, match='codex_lineage_unverifiable'):
        codex_activity_ns([_record(path)])


def test_empty_file_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / 'rollout-empty-file.jsonl'
    path.write_bytes(b'')

    with pytest.raises(RuntimeError, match='codex_lineage_unverifiable'):
        codex_activity_ns([_record(path)])


def test_binary_or_non_utf8_body_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / 'rollout-bin.jsonl'
    path.write_bytes(json.dumps(_meta('a')).encode('utf-8') + b'\n{"type":"event_msg","payload":{"type":"user_message"}}\xff\xfe\n')

    with pytest.raises(RuntimeError, match='codex_lineage_unverifiable'):
        codex_activity_ns([_record(path)])


def test_symlink_replacement_is_never_followed(tmp_path: Path) -> None:
    outside = _write(tmp_path / 'outside.jsonl', (_meta('out'), _event(1)))
    target = _write(tmp_path / 'rollout-link.jsonl', (_meta('a'), _event(1)))
    record = _record(target)
    target.unlink()
    os.symlink(outside, target)

    with pytest.raises(RuntimeError, match='symlink_detected'):
        codex_activity_ns([record])
    assert outside.read_text(encoding='utf-8')


def test_changed_during_scan_is_detected(tmp_path: Path) -> None:
    path = _write(tmp_path / 'rollout-drift.jsonl', (_meta('a'), _event(1)), mtime_days=90)
    record = _record(path)

    # 1. Version differs before open
    stamp = _at(0) / 1e9
    os.utime(path, (stamp, stamp))
    with pytest.raises(RuntimeError, match='candidate_modified_or_missing'):
        codex_activity_ns([record])

    # 2. Same size/mtime replacement with different inode
    path2 = _write(tmp_path / 'rollout-swap.jsonl', (_meta('a'), _event(1)), mtime_days=90)
    record2 = _record(path2)
    original = path2.read_bytes()
    replacement = tmp_path / 'replacement.jsonl'
    replacement.write_bytes(original.replace(SECRET.encode('utf-8'), b'REPLACED-history-body!'))
    st = path2.stat()
    os.utime(replacement, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.replace(replacement, path2)
    with pytest.raises(RuntimeError, match='candidate_modified_or_missing'):
        codex_activity_ns([record2])
    assert path2.read_bytes() == original.replace(SECRET.encode('utf-8'), b'REPLACED-history-body!')


def test_budgets_fail_closed(tmp_path: Path) -> None:
    first = _write(tmp_path / 'rollout-a.jsonl', (_meta('a'), _event(1)))
    second = _write(tmp_path / 'rollout-b.jsonl', (_meta('b'), _event(1)))
    records = [_record(first), _record(second)]

    with pytest.raises(RuntimeError, match='incomplete_evidence'):
        codex_activity_ns(records, max_files=1)
    with pytest.raises(RuntimeError, match='incomplete_evidence'):
        codex_activity_ns(records, max_file_bytes=1)
    with pytest.raises(RuntimeError, match='incomplete_evidence'):
        codex_activity_ns(records, max_total_bytes=len(first.read_bytes()) + len(second.read_bytes()) - 1)
    with pytest.raises(RuntimeError, match='incomplete_evidence'):
        codex_activity_ns(records, max_line_bytes=8)
    with pytest.raises(RuntimeError, match='incomplete_evidence'):
        codex_activity_ns(records, max_lines_per_file=1)
    inactive: set[Path] = set()
    with pytest.raises(RuntimeError, match='incomplete_evidence'):
        codex_activity_ns(records, inactive=inactive, max_files=1)
    assert inactive == set()


def test_unreadable_file_fails_closed(tmp_path: Path) -> None:
    path = _write(tmp_path / 'rollout-perm.jsonl', (_meta('a'), _event(1)))
    os.chmod(path, 0)
    try:
        if os.access(path, os.R_OK):
            pytest.skip('running with elevated privileges')
        with pytest.raises(RuntimeError, match='permission_denied'):
            codex_activity_ns([_record(path)])
    finally:
        os.chmod(path, 0o600)


def test_missing_file_and_duplicate_records(tmp_path: Path) -> None:
    path = _write(tmp_path / 'rollout-dup.jsonl', (_meta('a'), _event(1)))
    record = _record(path)

    assert codex_activity_ns([record, record]) == {path: _at(1)}

    path.unlink()
    with pytest.raises(RuntimeError, match='candidate_modified_or_missing'):
        codex_activity_ns([record])
    with pytest.raises(RuntimeError, match='candidate_modified_or_missing'):
        codex_activity_ns([record, TranscriptRecord(agent='agent1', provider='codex', path=path, rel_path='codex/x',
                                                    size_bytes=1, mtime=1.0, version=record.version.__class__(
                                                        record.version.dev, record.version.ino + 1, 1, 1, 1, 1))])


def test_rejects_non_codex_and_invalid_budgets(tmp_path: Path) -> None:
    path = _write(tmp_path / 'rollout-x.jsonl', (_meta('a'), _event(1)))
    record = _record(path)
    with pytest.raises(ValueError, match='invalid_history_provider'):
        codex_activity_ns([TranscriptRecord(agent='agent1', provider='omp', path=path, rel_path='omp/x',
                                             size_bytes=record.size_bytes, mtime=record.mtime, version=record.version)])
    for kwargs in ({'max_files': -1}, {'max_file_bytes': 0}, {'max_total_bytes': 0}, {'max_line_bytes': 0},
                   {'max_lines_per_file': 0}):
        with pytest.raises(RuntimeError, match='incomplete_evidence'):
            codex_activity_ns([record], **kwargs)  # type: ignore[arg-type]
    assert codex_activity_ns([]) == {}
