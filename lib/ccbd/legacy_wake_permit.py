"""One-shot, candidate-local permit for one named start to carry a legacy Codex wake record.

A record written before ``wake_barrier_v1`` carries no receipt, so an ordinary start proves
nothing and fences the agent (``wake_receipt_missing``). The installer may provision exactly
one manifest, ``legacy-wake.json``, in the owner-only release directory that holds the
installed candidate. Nothing else selects the alternate proof: no RPC field, environment
variable, project file, wildcard, automatic startup or restart. The permit is granted only to
an explicit named start of the one agent the manifest names: it is validated against the
running daemon and the live records under the start and chain locks, spent with a
same-directory rename, and published to the synchronous restore through a ``ContextVar`` that
is reset when the start returns. A spent permit is never granted again, whatever the start did.

Schema 2 is the distinct receipt-advancement grant. A record that does carry a valid
``wake_barrier_v1`` receipt may be advanced to the successor generation once, by the one named
start, with the launch sidecar's raw hash, the full pinned history digest and the exact
observed aborted turn bound in the manifest. Preflight proves the record, the sidecar and the
pinned history through the canonical continuity scanner, ``interrupted_wake_continuity
.advanced_checkpoint``: the rollout must reproduce the sealed revision at an exact conversation
line boundary and then append that one turn — its ``task_started``, the four injected messages
and its ``turn_aborted`` — up to the pinned revision, with nothing else. The two schemas are
mutually exclusive — schema 1 refuses a record with a receipt, schema 2 refuses a record
without one — and the legacy path is otherwise unchanged.

Schema 3 is the interrupted Pi counterpart. Pi's wake writes no receipt — it has no barrier —
so a Pi wake the daemon died inside stays a ``waking`` record with nothing to vouch for it but
what the installer captured while the wake cohort was still alive on this boot. The manifest
pins the record's raw digest, the launch sidecar's raw digest, the sealed journal boundary —
the message-free ``prefix_bytes``/``prefix_sha256``, the whole-journal ``history_sha256`` and
the sealed ``revision`` and ``leaf_id`` — and the wake cohort: the relay (the pane's terminal
process) and its direct gated child, which owned its own process group and session. The claim
proves the record, the sidecar, the provider, the lease, the scope and the record's own cohort
pins; that the cohort is retired and the journal is exactly the pinned rollout is the restore
helper's exclusion proof, after this start, never this claim's — this claim never opens the
journal.
"""
from __future__ import annotations

import contextvars
from dataclasses import dataclass
import hashlib
import json
import math
import os
import re
import stat
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

MANIFEST_NAME = 'legacy-wake.json'
SCHEMA = 1
ADVANCE_SCHEMA = 2
PROVIDER = 'codex'
FIELDS = frozenset({
    'schema', 'candidate_build_id', 'project_id', 'agent', 'provider', 'launch', 'session_id', 'record_sha256',
    'old_generation', 'expected_generation', 'boot_id', 'lower_ticks', 'upper_ticks', 'expiry_boottime', 'nonce',
})
ADVANCE_FIELDS = FIELDS | {'history_sha256', 'revision', 'turn_id', 'sidecar_sha256'}
PI_SCHEMA = 3
PI_PROVIDER = 'pi'
PI_FIELDS = FIELDS | {'sidecar_sha256', 'prefix_bytes', 'prefix_sha256', 'history_sha256', 'revision', 'leaf_id',
                      'relay_pid', 'relay_ticks', 'child_pid', 'child_ticks', 'child_pgid', 'child_sid'}
SCHEMA_PROVIDERS = {SCHEMA: PROVIDER, ADVANCE_SCHEMA: PROVIDER, PI_SCHEMA: PI_PROVIDER}
INT_FIELDS = frozenset({'schema', 'old_generation', 'expected_generation', 'lower_ticks', 'upper_ticks',
                        'prefix_bytes', 'relay_pid', 'relay_ticks', 'child_pid', 'child_ticks', 'child_pgid',
                        'child_sid'})
GRANTED, REFUSED, ABSENT = 'granted', 'refused', 'absent'
_MAX_BYTES = 16 * 1024
_NONCE = re.compile(r'[0-9a-f]{32}')
_SHA256 = re.compile(r'[0-9a-f]{64}')
_BOOT_ID = re.compile(r'[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}')
_TEXT = re.compile(r'[\x21-\x7e]{1,128}')
# The private release directory that holds the installed candidate, resolved from this module's own
# location: never cwd, project config or a caller-supplied path.
RELEASE_ROOT = Path(__file__).resolve().parents[3]
_current: contextvars.ContextVar[dict | None] = contextvars.ContextVar('legacy_wake_permit', default=None)


class PermitRefused(RuntimeError):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class Claim:
    """What a start learned about the manifest: ``permit`` is set only when it was spent for this start."""

    status: str
    permit: dict | None = None
    agent: str | None = None
    reason: str | None = None
    nonce: str | None = None

    @property
    def report(self) -> dict | None:
        if self.status == ABSENT:
            return None
        return {'status': self.status, 'agent': self.agent, 'reason': self.reason, 'nonce': self.nonce}


def current_permit() -> dict | None:
    """The permit the named start running in this context spent, else ``None``."""
    return _current.get()


@contextmanager
def migration_context(app, names):
    """Hold the permit for the synchronous start of the agents ``names`` names.

    Without a manifest this is an empty context. With one, the dispatcher's chain lock is held
    while the manifest is validated and spent and until the block ends; the start lock is the
    caller's. A manifest that is not this start's own (one named agent of this project) is
    reported or ignored and never consumed; this start's own manifest is consumed by every
    outcome but a replay.
    """
    if not _manifest_present():
        yield Claim(ABSENT)
        return
    lock = getattr(getattr(app, 'dispatcher', None), '_chain_transition_lock', None)
    if lock is None:
        yield _refused('dispatcher_unknown')
        return
    with lock:
        claim = _claim(app, tuple(names))
        if claim.permit is None:
            yield claim
            return
        token = _current.set(claim.permit)
        try:
            yield claim
        finally:
            _current.reset(token)


def manifest_path() -> Path:
    return RELEASE_ROOT / MANIFEST_NAME


def _manifest_present() -> bool:
    try:
        return os.path.lexists(manifest_path())
    except (OSError, ValueError):
        return False


def _claim(app, names) -> Claim:
    if sys.platform != 'linux' or not hasattr(time, 'CLOCK_BOOTTIME'):
        return _refused('platform_unsupported')
    try:
        fd, info, path = _open_manifest(RELEASE_ROOT)
    except (PermitRefused, OSError, ValueError) as exc:
        return _refused(getattr(exc, 'reason', 'manifest_unreadable'))
    try:
        permit = _parse(_read(fd))
        name = _requested(names)
        if name is None or permit['agent'] != name or permit['project_id'] != str(getattr(app, 'project_id', '')):
            return Claim(ABSENT)  # not this start's permit: left for the start it names
        nonce = permit['nonce']
        try:
            _validate(app, name, permit, info)
        except PermitRefused as exc:
            return _refused(_spend(permit, fd, info, path) or exc.reason, agent=name, nonce=nonce)
        except Exception:  # fail closed: anything the gate could not prove spends the permit
            return _refused(_spend(permit, fd, info, path) or 'permit_unproven', agent=name, nonce=nonce)
        spent = _spend(permit, fd, info, path)
        if spent is not None:
            return _refused(spent, agent=name, nonce=nonce)
        return Claim(GRANTED, permit=permit, agent=name, nonce=nonce)
    except PermitRefused as exc:
        return _refused(exc.reason)  # unreadable or malformed: nothing proves it is anyone's to spend
    finally:
        os.close(fd)


def _requested(names) -> str | None:
    from agents.models import AgentValidationError, normalize_agent_name

    if len(names) != 1:
        return None
    try:
        return normalize_agent_name(names[0])
    except AgentValidationError:
        return None


def _refused(reason: str, *, agent: str | None = None, nonce: str | None = None) -> Claim:
    return Claim(REFUSED, agent=agent, reason=reason, nonce=nonce)


def _require(condition, reason: str) -> None:
    if not condition:
        raise PermitRefused(reason)


def _open_manifest(root: Path) -> tuple[int, os.stat_result, Path]:
    for ancestor in (*reversed(root.parents), root):
        info = os.lstat(ancestor)
        _require(stat.S_ISDIR(info.st_mode), 'release_root_untrusted')
    _require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700, 'release_root_untrusted')
    path = root / MANIFEST_NAME
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_CLOEXEC', 0))
    try:
        info = os.fstat(fd)
        _require(stat.S_ISREG(info.st_mode), 'manifest_untrusted')
    except BaseException:
        os.close(fd)
        raise
    return fd, info, path


def _read(fd: int) -> bytes:
    chunks, total = [], 0
    while chunk := os.read(fd, 65536):
        total += len(chunk)
        _require(total <= _MAX_BYTES, 'manifest_invalid')
        chunks.append(chunk)
    return b''.join(chunks)


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, 'manifest_invalid')
        result[key] = value
    return result


def _constant(value):
    raise PermitRefused('manifest_invalid')


def _canonical_uuid(value: str) -> bool:
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _parse(raw: bytes) -> dict:
    try:
        data = json.loads(raw.decode('utf-8'), object_pairs_hook=_pairs, parse_constant=_constant)
    except (UnicodeDecodeError, ValueError) as exc:
        raise PermitRefused('manifest_invalid') from exc
    _require(isinstance(data, dict) and set(data) in (FIELDS, ADVANCE_FIELDS, PI_FIELDS), 'manifest_fields')
    permit = {}
    for key, value in data.items():
        if key in INT_FIELDS:
            _require(type(value) is int and value > 0, 'manifest_invalid')
        elif key == 'expiry_boottime':
            _require(type(value) in (int, float) and math.isfinite(value) and value > 0, 'manifest_invalid')
            value = float(value)
        elif key == 'leaf_id':
            _require(isinstance(value, str) and (not value or _TEXT.fullmatch(value) is not None),
                     'manifest_invalid')
        else:
            _require(isinstance(value, str) and _TEXT.fullmatch(value) is not None, 'manifest_invalid')
        permit[key] = value
    if permit['schema'] == ADVANCE_SCHEMA:
        _require(set(data) == ADVANCE_FIELDS, 'manifest_schema')
        _require(_SHA256.fullmatch(permit['revision']) and _SHA256.fullmatch(permit['history_sha256'])
                 and _SHA256.fullmatch(permit['sidecar_sha256']) and _canonical_uuid(permit['turn_id']),
                 'manifest_invalid')
    elif permit['schema'] == PI_SCHEMA:
        _require(set(data) == PI_FIELDS, 'manifest_schema')
        _require(_SHA256.fullmatch(permit['revision']) and _SHA256.fullmatch(permit['history_sha256'])
                 and _SHA256.fullmatch(permit['sidecar_sha256']) and _SHA256.fullmatch(permit['prefix_sha256'])
                 and _canonical_uuid(permit['session_id']), 'manifest_invalid')
        # The cohort the installer captured was a direct child owning its own group and session,
        # distinct from its relay; no authentic manifest can pin anything else.
        _require(permit['child_pgid'] == permit['child_pid'] and permit['child_sid'] == permit['child_pid']
                 and permit['relay_pid'] != permit['child_pid'], 'cohort_invalid')
    else:
        _require(set(data) == FIELDS, 'manifest_fields')
        _require(permit['schema'] == SCHEMA, 'manifest_schema')
    _require(_NONCE.fullmatch(permit['nonce']) and _SHA256.fullmatch(permit['record_sha256'])
             and _BOOT_ID.fullmatch(permit['boot_id']), 'manifest_invalid')
    _require(permit['expected_generation'] == permit['old_generation'] + 1, 'generation_not_next')
    _require(permit['lower_ticks'] <= permit['upper_ticks'], 'window_invalid')
    return permit


def _validate(app, name: str, permit: dict, info: os.stat_result) -> None:
    from provider_backends.residency.wake_receipt import boot_id

    _require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1,
             'manifest_untrusted')
    _require(permit['candidate_build_id'] == RELEASE_ROOT.name, 'candidate_mismatch')
    _require(permit['provider'] == SCHEMA_PROVIDERS[permit['schema']], 'provider_unsupported')
    _require(not os.path.lexists(_spent_path(permit['nonce'])), 'permit_replayed')
    _require(time.clock_gettime(time.CLOCK_BOOTTIME) < permit['expiry_boottime'], 'permit_expired')
    try:
        boot = boot_id()
    except RuntimeError as exc:  # NativeConflict: no real boot uuid
        raise PermitRefused('boot_id_unavailable') from exc
    _require(boot == permit['boot_id'], 'boot_changed')
    _require_daemon(app, permit, boot)
    runtime = _require_target(app, name, permit)
    _require_idle(app, name)
    if permit['schema'] == SCHEMA:
        _require_records(app, name, permit, runtime)
    elif permit['schema'] == ADVANCE_SCHEMA:
        _require_advancement(app, name, permit, runtime)
    else:
        _require_pi_records(app, name, permit, runtime)


def _require_daemon(app, permit: dict, boot: str) -> None:
    from ccbd.app_runtime.lifecycle import _validate_lease_holder
    from ccbd.startup_fence import StartupFenceError

    generation = permit['expected_generation']
    fence = getattr(app, 'expected_startup_fence', None)
    _require(fence is not None and int(fence.generation) == generation, 'startup_fence_mismatch')
    try:
        _validate_lease_holder(app, generation=generation)
    except StartupFenceError as exc:
        raise PermitRefused('lease_unmounted') from exc
    serving = getattr(app, 'lease', None)
    _require(serving is not None and int(serving.generation) == generation, 'lease_unmounted')
    lease = app.mount_manager.load_state()
    _require(lease is not None and str(lease.boot_id) == boot, 'boot_changed')


def _require_target(app, name: str, permit: dict):
    from ccbd.interactive_hibernation_restart import _stopped_unbound

    registry = getattr(app, 'registry', None)
    _require(registry is not None, 'runtime_unknown')
    runtime = registry.get(name)
    _require(runtime is not None and runtime.agent_name == name and runtime.project_id == permit['project_id'],
             'runtime_unknown')
    spec = registry.spec_for(name)
    _require(spec.provider == runtime.provider == SCHEMA_PROVIDERS[permit['schema']], 'provider_mismatch')
    _require(_stopped_unbound(runtime), 'runtime_not_stopped')
    return runtime


def _require_idle(app, name: str) -> None:
    """The restart busy gate, strictly: its sources must answer, then nothing may be pending."""
    from ccbd.handlers.project_restart import _restart_busy_gate

    dispatcher = app.dispatcher
    queue = getattr(dispatcher, 'queue', None)
    active_job = getattr(getattr(dispatcher, '_state', None), 'active_job', None)
    callback_edges = getattr(getattr(dispatcher, '_message_bureau', None), 'pending_callback_edges', None)
    _require(callable(queue) and callable(active_job) and callable(callback_edges), 'target_unknown')
    try:
        payload = queue(name)
        active_job(name)
        callback_edges()
    except Exception as exc:
        raise PermitRefused('target_unknown') from exc
    _require(isinstance(payload, dict) and isinstance(payload.get('agent'), dict), 'target_unknown')
    gate = _restart_busy_gate(app, agent_name=name)
    _require(gate.get('passed') is True and not gate.get('blockers'), 'target_busy')


def _require_records(app, name: str, permit: dict, runtime) -> None:
    from ccbd.interactive_hibernation import record_path
    from ccbd.interactive_hibernation_restart import _read, _sidecar_path
    from provider_backends.residency.wake_receipt import RECEIPT_KEY
    from terminal_runtime.retained_frame import read_record

    layout = app.paths
    _require(str(layout.project_id) == permit['project_id'], 'project_mismatch')
    record = record_path(layout, name)
    try:
        saved = read_record(record)
        raw = record.read_bytes()
        sidecar = _read(_sidecar_path(layout, name, runtime.provider))
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        raise PermitRefused('record_unreadable') from exc
    _require(hashlib.sha256(raw).hexdigest() == permit['record_sha256'], 'record_changed')
    _require(saved.get('phase') == 'waking' and RECEIPT_KEY not in saved, 'record_not_legacy')
    binding, checkpoint = saved.get('binding'), saved.get('checkpoint')
    _require(isinstance(binding, dict) and isinstance(checkpoint, dict), 'record_invalid')
    _require(binding.get('project_id') == permit['project_id'] and binding.get('agent') == name
             and binding.get('provider') == PROVIDER and binding.get('launch') == permit['launch'],
             'record_scope_mismatch')
    _require(checkpoint.get('session_id') == permit['session_id'], 'session_mismatch')
    _require(isinstance(sidecar, dict) and sidecar.get('agent_name') == name
             and sidecar.get('ccb_session_id') == permit['launch']
             and sidecar.get('codex_session_id') == permit['session_id'], 'launch_mismatch')


def _require_advancement(app, name: str, permit: dict, runtime) -> None:
    """Prove the receipted waking record, its launch sidecar and the pinned history live.

    The receipt must be present and valid — a schema 2 permit never carries the legacy
    missing-receipt path — and every pin must match the live bytes: the record digest (which
    binds the old checkpoint and its revision), the sidecar's raw hash, the full history
    digest, and the one aborted turn the history may append past the sealed revision.
    """
    from ccbd.interactive_hibernation import record_path
    from ccbd.interactive_hibernation_restart import _read, _sidecar_path
    from provider_backends.residency.native_pane import NativeConflict
    from provider_backends.residency.wake_receipt import RECEIPT_KEY, verify_abandoned_wake
    from terminal_runtime.retained_frame import read_record

    layout = app.paths
    _require(str(layout.project_id) == permit['project_id'], 'project_mismatch')
    record = record_path(layout, name)
    try:
        saved = read_record(record)
        raw = record.read_bytes()
        binding, checkpoint = saved.get('binding'), saved.get('checkpoint')
        sidecar_path = _sidecar_path(layout, name, runtime.provider)
        sidecar = _read(sidecar_path)
        sidecar_raw = sidecar_path.read_bytes()
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        raise PermitRefused('record_unreadable') from exc
    _require(hashlib.sha256(raw).hexdigest() == permit['record_sha256'], 'record_changed')
    _require(saved.get('phase') == 'waking' and RECEIPT_KEY in saved, 'receipt_missing')
    _require(isinstance(binding, dict) and isinstance(checkpoint, dict), 'record_invalid')
    _require(binding.get('project_id') == permit['project_id'] and binding.get('agent') == name
             and binding.get('provider') == PROVIDER and binding.get('launch') == permit['launch'],
             'record_scope_mismatch')
    _require(checkpoint.get('session_id') == permit['session_id'], 'session_mismatch')
    _require(isinstance(sidecar, dict) and sidecar.get('agent_name') == name
             and sidecar.get('ccb_session_id') == permit['launch']
             and sidecar.get('codex_session_id') == permit['session_id'], 'launch_mismatch')
    _require(hashlib.sha256(sidecar_raw).hexdigest() == permit['sidecar_sha256'], 'launch_changed')
    try:
        verify_abandoned_wake(saved)
    except NativeConflict as exc:
        raise PermitRefused(exc.reason) from exc
    # Only now is the record the approved one: its checkpoint's history path may be read.
    try:
        history = Path(checkpoint['session_path']).read_bytes()
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise PermitRefused('history_changed') from exc
    _require(hashlib.sha256(history).hexdigest() == permit['history_sha256'], 'history_changed')
    _require_suffix(history, checkpoint, permit)


def _require_suffix(history: bytes, checkpoint: dict, permit: dict) -> None:
    """The preflight turn proof: the canonical continuity scanner, refusals as ``PermitRefused``."""
    from ccbd.interrupted_wake_continuity import advanced_checkpoint
    from provider_backends.residency.native_pane import NativeConflict

    try:
        advanced_checkpoint(history, checkpoint, permit)
    except NativeConflict as exc:
        raise PermitRefused(exc.reason) from exc
    except KeyError as exc:  # the approved record's checkpoint names no revision to reproduce
        raise PermitRefused('record_invalid') from exc


def _require_pi_records(app, name: str, permit: dict, runtime) -> None:
    """Prove the original receiptless Pi waking record and its pinned launch sidecar.

    An interrupted Pi wake carries no receipt — Pi has no barrier to have written one — so
    the record must be the waking, receipt-less one, scoped to this project, agent and
    launch, its checkpoint still naming the pinned session, its launch sidecar still naming
    that session, and the manifest's wake cohort (the relay and gated child the installer
    captured alive) must be the relay this record's terminal pins name. That the cohort is
    retired and the journal is exactly the pinned rollout is the restore helper's exclusion
    proof; this claim never opens the journal.
    """
    from ccbd.interactive_hibernation import record_path
    from ccbd.interactive_hibernation_restart import _read, _sidecar_path
    from provider_backends.residency.wake_receipt import RECEIPT_KEY
    from terminal_runtime.retained_frame import read_record

    layout = app.paths
    _require(str(layout.project_id) == permit['project_id'], 'project_mismatch')
    record = record_path(layout, name)
    try:
        saved = read_record(record)
        raw = record.read_bytes()
        sidecar_path = _sidecar_path(layout, name, runtime.provider)
        sidecar = _read(sidecar_path)
        sidecar_raw = sidecar_path.read_bytes()
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        raise PermitRefused('record_unreadable') from exc
    _require(hashlib.sha256(raw).hexdigest() == permit['record_sha256'], 'record_changed')
    _require(saved.get('phase') == 'waking' and RECEIPT_KEY not in saved, 'record_not_legacy')
    binding, checkpoint = saved.get('binding'), saved.get('checkpoint')
    _require(isinstance(binding, dict) and isinstance(checkpoint, dict), 'record_invalid')
    _require(binding.get('project_id') == permit['project_id'] and binding.get('agent') == name
             and binding.get('provider') == PI_PROVIDER and binding.get('launch') == permit['launch'],
             'record_scope_mismatch')
    _require(checkpoint.get('session_id') == permit['session_id'], 'session_mismatch')
    _require(isinstance(sidecar, dict) and sidecar.get('agent_name') == name
             and sidecar.get('ccb_session_id') == permit['launch']
             and sidecar.get('pi_session_id') == permit['session_id'], 'launch_mismatch')
    _require(hashlib.sha256(sidecar_raw).hexdigest() == permit['sidecar_sha256'], 'launch_changed')
    _require(saved.get('terminal_pid') == permit['relay_pid']
             and saved.get('sleep_pane_pid') == permit['relay_pid'], 'cohort_mismatch')


def _spent_path(nonce: str) -> Path:
    return RELEASE_ROOT / f'{MANIFEST_NAME}.spent.{nonce}'


def _spend(permit: dict, fd: int, info: os.stat_result, path: Path) -> str | None:
    """Rename the opened manifest to its unique spent name; the refusal when that is impossible."""
    spent = _spent_path(permit['nonce'])
    if os.path.lexists(spent):
        return 'permit_replayed'  # never overwrite the record of an earlier spend
    try:
        os.rename(path, spent)
        dir_fd = os.open(RELEASE_ROOT, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        after = os.fstat(fd)
        there = os.stat(spent, follow_symlinks=False)
        _require((after.st_dev, after.st_ino) == (info.st_dev, info.st_ino)
                 and (there.st_dev, there.st_ino) == (info.st_dev, info.st_ino)
                 and not os.path.lexists(path), 'spend_unproven')
    except (OSError, ValueError, PermitRefused):
        return 'spend_unproven'
    return None


__all__ = ['ABSENT', 'ADVANCE_FIELDS', 'ADVANCE_SCHEMA', 'Claim', 'GRANTED', 'MANIFEST_NAME', 'PI_FIELDS',
           'PI_PROVIDER', 'PI_SCHEMA', 'PROVIDER', 'REFUSED', 'RELEASE_ROOT', 'SCHEMA', 'PermitRefused',
           'current_permit', 'manifest_path', 'migration_context']
