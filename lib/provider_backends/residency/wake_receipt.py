"""Durable ownership proof for a gated native wake.

Invariant: a provider spawned by a barrier-capable relay cannot reach its exec
until ccbd has atomically persisted the child's kernel identity in the daemon
record. A versioned receipt with ``child=None`` therefore proves nothing was
authorized; a receipt naming a child means the provider may have executed. A
record without a versioned receipt proves neither and stays fenced.
"""
from __future__ import annotations

import os
import re
import secrets
import sys

from provider_backends.residency.native_pane import NativeConflict, _require
from provider_backends.residency import transport

BARRIER = 'wake_barrier_v1'
RECEIPT_KEY = 'wake_receipt'
PREPARE = 'prepare_wake'
COMMIT = 'commit_wake'
_BOOT_ID = re.compile(r'[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}')
_TOKEN = re.compile(r'[0-9a-f]{32}')
_GONE = (FileNotFoundError, ProcessLookupError)
_DEAD = (b'Z', b'X', b'x')


def new_token():
    return secrets.token_hex(16)


def boot_id():
    """The real Linux boot uuid; a hostname fallback is not a process identity."""
    try:
        value = open('/proc/sys/kernel/random/boot_id', encoding='ascii').read().strip()
    except (OSError, UnicodeError) as exc:
        raise NativeConflict('boot_id_unavailable') from exc
    _require(_BOOT_ID.fullmatch(value) is not None, 'boot_id_unavailable')
    return value


def fields(pid):
    """``/proc/<pid>/stat`` fields after the comm, or ``None`` when the process is gone.

    Anything that cannot be proven gone (unreadable or malformed) is unknown
    and refuses; it is never read as exited.
    """
    try:
        with open(f'/proc/{int(pid)}/stat', 'rb') as stream:
            value = stream.read().rsplit(b')', 1)[1].split()
    except _GONE:
        return None
    except (OSError, IndexError, ValueError, TypeError) as exc:
        raise NativeConflict('process_unknown') from exc
    _require(len(value) > 19, 'process_unknown')
    return value


def process_identity(pid):
    """``[pid, start_ticks, ppid, pgid, sid]`` of one live process, read strictly."""
    value = fields(pid)
    _require(value is not None and value[0] not in _DEAD, 'process_unknown')
    try:
        return [int(pid), int(value[19]), int(value[1]), int(value[2]), int(value[3])]
    except ValueError as exc:
        raise NativeConflict('process_unknown') from exc


def relay_identity(pid):
    """``[pid, start_ticks]`` of the authenticated relay peer."""
    return process_identity(pid)[:2]


def child_identity(pid):
    """``[pid, start_ticks, pgid]`` of the gated child, read strictly."""
    identity = process_identity(pid)
    return identity[:2] + [identity[3]]


def intent(token, relay, boot):
    """The receipt persisted before the relay is asked to prepare anything."""
    return dict(barrier=BARRIER, token=token, boot_id=boot, relay=list(relay), child=None)


def prepared(receipt, reply, *, relay_pid):
    """Validate the relay's ``prepare_wake`` answer against strict ``/proc`` state.

    The answer must echo the persisted token and relay identity. The child must
    be that relay's live direct child and a session leader whose process group
    is itself, so every process the provider ever starts stays in its session.
    """
    _require(reply.get('barrier') == BARRIER and reply.get('token') == receipt['token']
             and reply.get('phase') == 'waking' and reply.get('relay') == receipt['relay'], 'wake_reply_conflict')
    child = reply.get('child')
    _require(_triple(child), 'wake_child_unknown')
    identity = process_identity(child[0])
    _require(identity[:3] == [child[0], child[1], relay_pid] and identity[3:] == [child[0], child[0]],
             'wake_child_unknown')
    return {**receipt, 'child': [child[0], child[1], child[2]]}


def _pid(value):
    return type(value) is int and value > 0


def _pair(value):
    return isinstance(value, list) and len(value) == 2 and all(_pid(item) for item in value)


def _triple(value):
    return (isinstance(value, list) and len(value) == 3 and all(_pid(item) for item in value)
            and value[2] == value[0])


def _exited(pid, start):
    value = fields(pid)
    return value is None or value[0] in _DEAD or int(value[19]) != start


def _session_alive(session):
    """Any live process in the gated child's session, including one that moved
    to another group inside it. A process whose state cannot be read refuses."""
    try:
        entries = list(os.scandir('/proc'))
    except OSError as exc:
        raise NativeConflict('process_unknown') from exc
    for entry in entries:
        if not entry.name.isdigit():
            continue
        value = fields(entry.name)
        if value is not None and value[0] not in _DEAD and (int(value[2]) == session or int(value[3]) == session):
            return True
    return False


def verify_wake_child_gone(saved):
    """Prove the gated child of a waking record can no longer run, or refuse.

    Validates the receipt and the record's identity: the real boot uuid, the
    ``waking`` phase and a relay pid equal to the terminal and sleeping
    renderer pids. A recorded ``child=None`` proves nothing was authorized. A
    recorded child must be provably dead with no live process left in its
    process group or session; unreadable state refuses. The relay and the
    recorded ancestry may still be alive here. Returns the validated receipt;
    refusal is ``NativeConflict`` with a reason code.
    """
    receipt = _validated_receipt(saved)
    if receipt['child'] is not None:
        _require(_exited(receipt['child'][0], receipt['child'][1]), 'wake_child_alive')
        _require(not _session_alive(receipt['child'][0]), 'wake_group_alive')
    return receipt


def _validated_receipt(saved):
    _require(isinstance(saved, dict) and RECEIPT_KEY in saved, 'wake_receipt_missing')
    receipt = saved[RECEIPT_KEY]
    # ``child`` must be explicit: only a recorded ``None`` proves nothing was authorized.
    _require(isinstance(receipt, dict) and receipt.get('barrier') == BARRIER
             and isinstance(receipt.get('token'), str) and _TOKEN.fullmatch(receipt['token'])
             and isinstance(receipt.get('boot_id'), str) and _BOOT_ID.fullmatch(receipt['boot_id'])
             and _pair(receipt.get('relay')) and 'child' in receipt
             and (receipt['child'] is None or _triple(receipt['child'])), 'wake_receipt_invalid')
    _require(saved.get('phase') == 'waking'
             and receipt['relay'][0] == saved.get('terminal_pid') == saved.get('sleep_pane_pid'), 'receipt_conflict')
    _require(receipt['boot_id'] == boot_id(), 'boot_changed')
    return receipt


def verify_live_wake(saved, relay_pid, child_pid):
    """A keyboard handoff belongs to the exact live pair recorded before exec."""
    receipt = _validated_receipt(saved)
    _require(receipt['relay'] == relay_identity(relay_pid), 'receipt_conflict')
    child = receipt['child']
    _require(child and child[0] == child_pid and process_identity(child_pid) ==
             [child_pid, child[1], relay_pid, child_pid, child_pid], 'wake_child_unknown')
    return receipt


def verify_abandoned_wake(saved):
    """Prove an interrupted gated wake left no provider behind, or refuse.

    Everything ``verify_wake_child_gone`` proves, and additionally the relay
    and the recorded ancestry must be provably gone. Pane, history and
    provider checks belong to the caller. The record is not changed; the
    caller drops the receipt from its in-memory copy. Returns the validated
    receipt; refusal is ``NativeConflict`` with a reason code.
    """
    receipt = verify_wake_child_gone(saved)
    ancestry = saved.get('ancestry')
    _require(isinstance(ancestry, list) and all(_pair(item) for item in ancestry), 'receipt_conflict')
    _require(_exited(*receipt['relay']), 'relay_alive')
    _require(all(_exited(*item) for item in ancestry), 'ancestry_alive')
    return receipt
