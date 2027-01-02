"""One-shot advancement of an interrupted Codex wake record to the settled turn the wake appended.

An interrupted gated wake may have let its provider run long enough to append exactly one turn
to the rollout before it died. Ordinary startup proves only the checkpoint the record sealed,
finds the history moved and fences the agent. A schema-2 ``legacy-wake.json`` permit pins the
whole rollout (``history_sha256``), the checkpoint after it (``revision``) and the aborted turn
(``turn_id``) for one named start. Here that start proves, from the pinned bytes, that the
rollout is the sealed checkpoint at an exact line boundary followed by that one aborted turn and
nothing else, and holds Codex's writer locks while it proves and publishes. The advanced
checkpoint exists in memory only until the caller's first atomic record write.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import errno
import hashlib
import json
from pathlib import Path
from uuid import UUID

from provider_backends.residency.native_pane import NativeConflict, _require

SCHEMA = 2
# The conversation an interrupted wake may have appended: what Codex injects for one submitted
# turn, before any model output, in this order.
ABORTED_TURN_ROLES = ('developer', 'user', 'user', 'developer')
_DIGEST_LINES = frozenset({'response_item', 'compacted'})
_CLOSING = frozenset({'task_complete', 'turn_aborted'})


def is_continuity(permit) -> bool:
    """Whether ``permit`` is the schema-2 advancement permit; a legacy permit is schema 1."""
    return permit is not None and permit.get('schema') == SCHEMA


@contextmanager
def exclusion(saved, sessions_root, permit):
    """Hold Codex's writer coordination and this session's UUID lock across proof and publication.

    The locks ``legacy_codex_owner.legacy_exclusion`` takes, without its legacy process-cohort
    scan: a receipt record proves its child, relay and ancestry through ``verify_abandoned_wake``.
    """
    from ccbd.legacy_codex_owner import _writers

    with ExitStack() as stack:
        try:
            root = Path(sessions_root)
            rollout = Path(saved['checkpoint']['session_path'])
            sid = permit['session_id']
            _require(str(UUID(sid)) == sid == saved['checkpoint']['session_id'] and root.name == 'sessions'
                     and root.resolve(strict=True) == root and rollout.resolve(strict=True) == rollout
                     and rollout.is_relative_to(root) and rollout.is_file(), 'continuity_session_unknown')
            stack.enter_context(_writers(root.parent, sid))
        except OSError as exc:
            raise NativeConflict('continuity_writer_busy' if exc.errno == errno.EAGAIN
                                 else 'continuity_owner_unknown') from exc
        except (ValueError, TypeError, KeyError, IndexError) as exc:
            raise NativeConflict('continuity_session_unknown') from exc
        yield


def advanced_checkpoint(raw: bytes, sealed: dict, permit: dict) -> dict:
    """``sealed`` advanced to the permit's revision when ``raw`` is exactly the approved rollout.

    ``raw`` is the whole rollout and its SHA-256 must be the pinned ``history_sha256``. The
    sealed revision must be reproduced at an exact ``response_item``/``compacted`` line boundary.
    Every complete line after it must be the approved continuation: only turns begun before the
    boundary may settle there, exactly one ``task_started`` for the pinned turn, exactly the
    ``ABORTED_TURN_ROLES`` messages inside it and its ``turn_aborted`` after the last of them. No
    other turn, conversation item, compaction or session header may follow the boundary, and the
    digest over the whole file must be the pinned revision. Refusal is ``NativeConflict``.
    """
    turn = _canonical(permit.get('turn_id'))
    _require(turn is not None and hashlib.sha256(raw).hexdigest() == permit['history_sha256'],
             'history_changed')
    lines = raw.split(b'\n')
    _require(len(lines) > 1 and not lines[-1], 'not_durable')  # the last line is complete
    digest, started, roles = hashlib.sha256(), set(), []
    sealed_at, stage = False, 'before'
    for line in lines[:-1]:
        line += b'\n'
        item = _decode(line)
        kind = item.get('type')
        if kind in _DIGEST_LINES:
            digest.update(line)
            if not sealed_at:
                sealed_at = digest.hexdigest() == sealed['revision']
                continue
        elif not sealed_at:
            if prior := _turn_event(item, 'task_started'):
                started.add(prior)
            continue
        _require(kind not in ('compacted', 'session_meta'), 'history_changed')
        if kind == 'response_item':
            payload = _payload(item)
            _require(stage == 'turn' and len(roles) < len(ABORTED_TURN_ROLES)
                     and payload.get('type') == 'message' and payload.get('role') == ABORTED_TURN_ROLES[len(roles)],
                     'history_changed')
            roles.append(payload['role'])
        elif kind == 'event_msg':
            payload = _payload(item)
            name, turn_id = payload.get('type'), payload.get('turn_id')
            if name == 'task_started':
                _require(stage == 'before' and turn_id == turn, 'history_changed')
                stage = 'turn'
            elif name in _CLOSING:
                if turn_id == turn:
                    _require(name == 'turn_aborted' and stage == 'turn'
                             and len(roles) == len(ABORTED_TURN_ROLES), 'history_changed')
                    stage = 'after'
                else:
                    _require(turn_id in started, 'history_changed')
    _require(stage == 'after' and digest.hexdigest() == permit['revision'], 'history_changed')
    return {**sealed, 'revision': permit['revision']}


def _canonical(value):
    try:
        return value if isinstance(value, str) and str(UUID(value)) == value else None
    except ValueError:
        return None


def _decode(line: bytes) -> dict:
    try:
        item = json.loads(line)
    except ValueError as exc:
        raise NativeConflict('history_changed') from exc
    _require(isinstance(item, dict), 'history_changed')
    return item


def _payload(item: dict) -> dict:
    payload = item.get('payload')
    return payload if isinstance(payload, dict) else {}


def _turn_event(item: dict, name: str):
    """The ``turn_id`` of the ``event_msg`` of kind ``name``, else ``None``."""
    payload = _payload(item)
    return payload.get('turn_id') if item.get('type') == 'event_msg' and payload.get('type') == name else None
