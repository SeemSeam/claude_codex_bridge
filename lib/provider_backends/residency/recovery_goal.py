"""One-shot, candidate-local grant for one exact gated Codex wake to resume with goals disabled.

An interactive Codex resume of a thread that holds a saved paused goal opens a question only
the human may answer, so an unattended recovery of that thread never converges. The operator
may provision exactly one manifest, ``recovery-goal.json``, in the owner-only candidate root
that holds this module, once the ordinary verified restore has parked the approved relay.
Nothing else selects the override: no RPC field, environment variable, project configuration,
launch sidecar or provider-owned record. The daemon spends it only on the barrier-capable
Codex wake it names, pinned to the daemon, the parked relay, the binding, the exact
checkpoint, the boot and an expiry; every other wake never sees it. The manifest is validated
read-only first, then spent with a same-directory rename before the provider command is
built, so no wake uses it twice and an interrupted wake cannot replay it. The spent marker
is the only trace.

A wake nobody asked for by name, the one a foreground open of the project asks for every
sleeping pane at once, never spends the grant: it runs inside :func:`withheld`, and a grant
addressed to that very wake refuses it (``recovery_grant_pending``) and stays on disk for the
wake it names.
"""
from __future__ import annotations

import contextvars
import json
import os
import re
import shlex
import stat
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

from provider_backends.residency import wake_receipt
from provider_backends.residency.native_pane import NativeConflict, _require

MANIFEST_NAME = 'recovery-goal.json'
SCHEMA = 1
FIELDS = frozenset({
    'schema', 'nonce', 'candidate_root', 'daemon_pid', 'daemon_ticks', 'relay_pid', 'relay_ticks',
    'project_id', 'agent', 'launch', 'pane', 'socket', 'session_id', 'revision', 'boot_id', 'expiry_boottime',
})
INT_FIELDS = frozenset({'schema', 'daemon_pid', 'daemon_ticks', 'relay_pid', 'relay_ticks'})
GOALS_OFF = ('-c', 'features.goals=false')
# The private candidate root that holds the installed candidate, resolved from this module's own
# location: never cwd, project config or a caller-supplied path.
RELEASE_ROOT = Path(__file__).resolve().parents[3]
_MAX_BYTES = 16 * 1024
_NONCE = re.compile(r'[0-9a-f]{32}')
_SHA256 = re.compile(r'[0-9a-f]{64}')
_BOOT_ID = re.compile(r'[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}')
_TEXT = re.compile(r'[^\x00-\x1f\x7f]{1,1024}')
_PUNCTUATION = frozenset('();<>|&')
_withheld: contextvars.ContextVar[bool] = contextvars.ContextVar('recovery_goal_withheld', default=False)


def manifest_path() -> Path:
    return RELEASE_ROOT / MANIFEST_NAME


def spent_path(nonce: str) -> Path:
    return RELEASE_ROOT / f'{MANIFEST_NAME}.spent.{nonce}'


def identity(pid: int) -> list[int]:
    """``[pid, start_ticks]`` of a live process, as the manifest pins the daemon and the relay."""
    return wake_receipt.process_identity(pid)[:2]


def claim(pane, checkpoint, *, relay) -> dict | None:
    """Spend the grant addressed to this exact gated wake; ``None`` when there is none.

    Invariant: the manifest is this wake's own only when it names the calling daemon and this
    pane's project, agent, launch, pane and tmux socket; anything else is left untouched for
    the wake it names. ``relay``, consulted only then, yields the authenticated ``[pid,
    start_ticks]`` of the parked relay. This wake's own grant is validated read-only against the
    live relay, the checkpoint, the boot and its expiry, and is spent by every outcome but a
    replay: a refused one is never left for a later attempt. A manifest that cannot be read or
    parsed proves nothing about whose it is and is refused unspent. The returned grant has been
    renamed away already: the caller may use it for this wake only. Refusal is ``NativeConflict``.
    """
    try:
        fd, info, path = _open_manifest(RELEASE_ROOT)
    except FileNotFoundError:
        return None
    try:
        grant = _parse(_read(fd))
        if not _addressed(pane, grant):
            return None
        try:
            _validate(pane, checkpoint, grant, info, relay())
        except NativeConflict:
            _spend(grant, fd, info, path)
            raise
        _require((spent := _spend(grant, fd, info, path)) is None, spent)
        return grant
    finally:
        os.close(fd)


@contextmanager
def withheld():
    """The scope of a wake nobody asked for by name: the operator's grant is not this wake's to spend."""
    token = _withheld.set(True)
    try:
        yield
    finally:
        _withheld.reset(token)


def withheld_here() -> bool:
    """Whether the wake running in this context may not spend the grant."""
    return _withheld.get()


def pending(pane) -> bool:
    """Whether a manifest is addressed to this daemon and pane; read-only, it spends nothing.

    The wake nobody asked for by name asks this where another would :func:`claim`: a manifest
    that is not this pane's is nobody's here, and one that is stays for the wake it names.
    Refusal is ``NativeConflict`` exactly where :func:`claim` refuses, and nothing is renamed.
    """
    try:
        fd, _info, _path = _open_manifest(RELEASE_ROOT)
    except FileNotFoundError:
        return False
    try:
        return _addressed(pane, _parse(_read(fd)))
    finally:
        os.close(fd)


def disable_goals(command: str, invocation: str, session_id: str) -> str:
    """``command`` with ``-c features.goals=false`` inserted before the terminal ``resume`` of its invocation.

    Invariant: ``invocation`` is the launch's ``codex_native_invocation``, the canonical local
    ``exec`` plus ``shlex.join`` argv the launcher generated, and it must be the exact suffix of
    the computed ``command``. Only a canonical single command ending in ``resume <session_id>``
    is accepted: shell operators, ``--remote``, ``fork``, ``app-server``, a second ``resume``
    and any existing goals switch refuse. Everything else, unsets, environment, permissions,
    sandbox and identity options, is kept byte for byte and ``codex_native_invocation`` itself
    is not changed. Refusal is ``NativeConflict``.
    """
    argv = _resume_argv(invocation, session_id)
    suffix = '; ' + invocation
    _require(command == invocation or command.endswith(suffix), 'invocation_mismatch')
    # Everything before the invocation, including its ``'; '`` separator, stays byte for byte.
    return command[:-len(invocation)] + 'exec ' + shlex.join([*argv[:-2], *GOALS_OFF, *argv[-2:]])


def _resume_argv(invocation, session_id) -> list[str]:
    _require(isinstance(invocation, str) and isinstance(session_id, str) and _canonical_uuid(session_id),
             'invocation_invalid')
    lexer = shlex.shlex(invocation, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError as exc:  # unterminated quote or escape
        raise NativeConflict('invocation_invalid') from exc
    _require(not any(set(token) & _PUNCTUATION for token in tokens), 'invocation_compound')
    _require(tokens[:1] == ['exec'], 'invocation_invalid')
    argv = tokens[1:]
    _require('exec ' + shlex.join(argv) == invocation, 'invocation_invalid')  # the canonical round trip
    _require(len(argv) >= 3 and not argv[0].startswith('-'), 'invocation_invalid')
    _require(argv[-2:] == ['resume', session_id] and argv.count('resume') == 1, 'resume_mismatch')
    _require(not any(token in {'fork', 'app-server'} or token.startswith('--remote') for token in argv),
             'invocation_unsupported')
    _require(not _goals_switch(argv), 'goals_conflict')
    return argv


def _goals_switch(argv) -> bool:
    """Any existing switch of the goals feature: a second one would be ambiguous, not additive."""
    for index, token in enumerate(argv):
        if 'features.goals' in token or token == 'goals':
            return True
        if token in {'--enable', '--disable'} and index + 1 < len(argv) and 'goals' in argv[index + 1]:
            return True
        if token.startswith(('--enable=', '--disable=')) and 'goals' in token:
            return True
    return False


def _addressed(pane, grant: dict) -> bool:
    rt = pane.runtime
    return ([grant['daemon_pid'], grant['daemon_ticks']] == identity(os.getpid())
            and grant['project_id'] == rt.project_id and grant['agent'] == rt.agent_name
            and grant['launch'] == pane.launch['ccb_session_id']
            and grant['pane'] == rt.pane_id and grant['socket'] == rt.tmux_socket_path)


def _validate(pane, checkpoint, grant: dict, info: os.stat_result, relay) -> None:
    _require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1,
             'manifest_untrusted')
    _require(grant['candidate_root'] == str(RELEASE_ROOT), 'candidate_mismatch')
    _require(not os.path.lexists(spent_path(grant['nonce'])), 'grant_replayed')
    _require(time.clock_gettime(time.CLOCK_BOOTTIME) < grant['expiry_boottime'], 'grant_expired')
    _require(wake_receipt.boot_id() == grant['boot_id'], 'boot_changed')
    _require([grant['relay_pid'], grant['relay_ticks']] == list(relay), 'relay_changed')
    _require(checkpoint.get('session_id') == grant['session_id']
             and pane.launch.get('codex_resume_id') == grant['session_id'], 'session_mismatch')
    _require(checkpoint.get('revision') == grant['revision'], 'history_changed')


def _open_manifest(root: Path) -> tuple[int, os.stat_result, Path]:
    path = root / MANIFEST_NAME
    # No grant is normal, including in an unpacked 0755 release. Only a
    # present grant may require the private installer-controlled location.
    path.lstat()
    for ancestor in (*reversed(root.parents), root):
        info = os.lstat(ancestor)
        _require(stat.S_ISDIR(info.st_mode), 'candidate_root_untrusted')
    _require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700, 'candidate_root_untrusted')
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


def _spend(grant: dict, fd: int, info: os.stat_result, path: Path) -> str | None:
    """Rename the opened manifest to its unique spent name; the refusal when that is impossible."""
    spent = spent_path(grant['nonce'])
    if os.path.lexists(spent):
        return 'grant_replayed'  # never overwrite the record of an earlier spend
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
    except (OSError, ValueError, NativeConflict):
        return 'spend_unproven'
    return None


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, 'manifest_invalid')
        result[key] = value
    return result


def _constant(value):
    raise NativeConflict('manifest_invalid')


def _canonical_uuid(value: str) -> bool:
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _parse(raw: bytes) -> dict:
    try:
        data = json.loads(raw.decode('utf-8'), object_pairs_hook=_pairs, parse_constant=_constant)
    except (UnicodeDecodeError, ValueError) as exc:
        raise NativeConflict('manifest_invalid') from exc
    _require(isinstance(data, dict) and set(data) == FIELDS, 'manifest_fields')
    grant = {}
    for key, value in data.items():
        if key in INT_FIELDS:
            _require(type(value) is int and value > 0, 'manifest_invalid')
        elif key == 'expiry_boottime':
            _require(type(value) in (int, float) and 0 < value <= 1e15, 'manifest_invalid')  # finite CLOCK_BOOTTIME seconds
            value = float(value)
        else:
            _require(isinstance(value, str) and _TEXT.fullmatch(value) is not None, 'manifest_invalid')
        grant[key] = value
    _require(grant['schema'] == SCHEMA, 'manifest_schema')
    _require(_NONCE.fullmatch(grant['nonce']) and _SHA256.fullmatch(grant['revision'])
             and _BOOT_ID.fullmatch(grant['boot_id']) and _canonical_uuid(grant['session_id']),
             'manifest_invalid')
    return grant


__all__ = ['FIELDS', 'GOALS_OFF', 'MANIFEST_NAME', 'RELEASE_ROOT', 'SCHEMA', 'claim', 'disable_goals', 'identity',
           'manifest_path', 'pending', 'spent_path', 'withheld', 'withheld_here']
