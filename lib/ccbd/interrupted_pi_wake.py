"""One-shot advancement of an interrupted, receiptless Pi wake record to the startup metadata the wake appended.

Pi's native wake is not gated: its ``waking`` record carries no receipt, so an ordinary start
proves nothing and fences the agent for good. A schema-3 ``legacy-wake.json`` permit, granted to
one named start of the one agent it names, pins the record and its launch sidecar byte for byte,
the journal archive the sealed checkpoint sealed (``prefix_bytes``, ``prefix_sha256``), the whole
journal after the wake (``history_sha256``), the checkpoint it inspects to (``revision``,
``leaf_id``) and the kernel identities of the relay and the child the wake started. Here that
start proves the wake is over and the advanced checkpoint exists in memory only, under an
exclusion nothing else can cross: a Linux read lease on the journal's inode, held through the
proof and the publication. ``preflight`` is the operator's dry run of every part of the proof
that does not need the cohort retired; ``cohort`` captures what the manifest must pin. Provider
history is never rewritten.
"""
from __future__ import annotations

from contextlib import contextmanager, suppress
import errno
import fcntl
import hashlib
import json
import os
import signal
import socket as unix_socket
import stat
from pathlib import Path
import time

from provider_backends.pi.interactive_residency import checkpoint
from provider_backends.pi.session import validate_native_session_binding
from provider_backends.residency import transport
from provider_backends.residency.native_pane import NativeConflict, _require
from provider_backends.residency.pane_terminal import terminal_socket
from provider_backends.residency.pi import _history_bytes, _read_history
from provider_backends.residency.wake_receipt import boot_id, process_identity

SCHEMA = 3
# What Pi appends when it resumes a journal without messages: its startup metadata again, in this
# order, repeating for each entry the values it recorded last.
APPENDED = {'model_change': ('provider', 'modelId'), 'thinking_level_change': ('thinkingLevel',)}
# The entries of a journal without messages, exactly as ``interactive_residency.checkpoint`` recognizes one.
MESSAGE_FREE = frozenset({'session', 'session_info', *APPENDED})
COHORT = ('relay_pid', 'relay_ticks', 'child_pid', 'child_ticks', 'child_pgid', 'child_sid')
# Launch fields no other process of this user may name: the managed state and runtime directories.
NEEDLES = ('pi_state_dir', 'pi_home', 'pi_session_dir', 'pi_data_dir', 'managed_home', 'runtime_dir')
_MAX_BYTES = 64 * 1024 * 1024


def _check(ok, reason):
    if not ok:
        raise NativeConflict(reason)


def _native(call):
    """``call()`` with every refusal a ``NativeConflict``: an unreadable path or a malformed identity names nothing it could prove."""
    try:
        return call()
    except OSError as exc:
        raise NativeConflict('pi_writer_busy' if exc.errno == errno.EAGAIN else 'pi_owner_unknown') from exc
    except (ValueError, TypeError, KeyError, IndexError) as exc:
        raise NativeConflict('pi_identity_unknown') from exc


def is_continuity(permit) -> bool:
    """Whether ``permit`` is the schema-3 Pi permit."""
    return permit is not None and permit.get('schema') == SCHEMA


def advanced_checkpoint(raw: bytes, sealed: dict, permit: dict) -> dict:
    """``sealed`` advanced to the permit's leaf and revision when ``raw`` is exactly the approved journal.

    ``raw`` is the whole journal and its SHA-256 must be the pinned ``history_sha256``. Its first
    ``prefix_bytes`` bytes are the archive the sealed checkpoint sealed: the pinned
    ``prefix_sha256``, a message-free journal whose canonical digest and leaf are the sealed
    revision and leaf. The sealed ``empty_journal_bytes`` is that boundary when the checkpoint
    carries one; otherwise the pinned archive alone fixes it, never a search for a matching
    digest. After the boundary follow, in this order, exactly one ``model_change`` and one
    ``thinking_level_change``: each linked to the entry before it from the sealed leaf, repeating
    the values the prefix recorded last, with ids used nowhere before. No message, other metadata,
    branch, partial line or longer tail is accepted. The canonical checkpoint of the whole journal
    must equal the pinned revision and leaf. Refusal is ``NativeConflict``.
    """
    size = permit.get('prefix_bytes')
    _require(type(size) is int and 0 < size < len(raw) and sealed.get('empty_journal_bytes', size) == size
             and hashlib.sha256(raw).hexdigest() == permit['history_sha256']
             and hashlib.sha256(raw[:size]).hexdigest() == permit['prefix_sha256'], 'history_changed')
    prefix, tail = raw[:size], raw[size:].split(b'\n')
    revision, leaf = _scan(prefix, sealed['session_id'])
    _require(revision == sealed['revision'] and leaf == sealed['leaf_id'], 'history_changed')
    rows = [_decode(line) for line in prefix.split(b'\n')[:-1]]
    _require(all(row.get('type') in MESSAGE_FREE for row in rows), 'history_changed')
    _require(len(tail) == 3 and not tail[2], 'history_changed')  # two complete lines and nothing after them
    appended, previous = {}, leaf
    for kind, line in zip(APPENDED, tail):
        entry = _decode(line + b'\n')
        _require(entry.get('type') == kind and entry.get('parentId') == previous, 'history_changed')
        previous = entry.get('id')
        _require(isinstance(previous, str) and previous, 'history_changed')
        appended[kind] = entry
    for kind, keys in APPENDED.items():
        last = next((row for row in reversed(rows) if row.get('type') == kind), None)
        _require(last is not None and all(appended[kind].get(key) == last.get(key) for key in keys),
                 'history_changed')
    advanced = _checkpoint(raw, sealed)
    _require(advanced['revision'] == permit['revision'] and advanced['leaf_id'] == permit['leaf_id'],
             'history_changed')
    return advanced


def cohort(binding, saved) -> dict:
    """The live wake cohort a schema-3 manifest must pin, captured before anything is stopped.

    The relay is the record's terminal and sleeping pane pid, alive and serving the terminal
    socket behind the launch's private editor socket (same uid, ``SO_PEERCRED``). Its one live
    child is the wake: a direct child that leads its own process group and session. The process
    serving the editor socket must be that child or a direct descendant inside its group and
    session; its ancestry back to the child is returned as ``editor`` beside the kernel
    identities, for the operator's evidence. Nothing is sent on either socket. Refusal is
    ``NativeConflict``.
    """
    relay = saved.get('terminal_pid')
    _check(saved.get('phase') == 'waking' and 'wake_receipt' not in saved
           and type(relay) is int and relay > 1 and saved.get('sleep_pane_pid') == relay, 'pi_identity_unknown')
    _check(_peer(terminal_socket(binding.editor)) == relay, 'pi_relay_unknown')
    identity = process_identity(relay)
    children = sorted(transport.children(relay))
    _check(len(children) == 1, 'pi_child_unknown')
    child = process_identity(children[0])
    _check(child[2:] == [relay, child[0], child[0]], 'pi_child_unknown')
    try:
        pid = _peer(binding.editor)
    except (ConnectionRefusedError, FileNotFoundError):
        pid = child[0]  # the shell child is the editor, or the editor is down; its group and session still hold it
    editor = []
    while pid != child[0]:
        member = process_identity(pid)
        editor.append(member[:2])
        _check(member[3:] == [child[0], child[0]] and len(editor) < 8, 'pi_editor_unknown')
        pid = member[2]
    return dict(relay_pid=relay, relay_ticks=identity[1], child_pid=child[0], child_ticks=child[1],
                child_pgid=child[3], child_sid=child[4], boot_id=boot_id(), editor=editor)


def preflight(source, name, permit) -> dict:
    """Prove, before anything is stopped, that ``permit`` carries exactly this record's interrupted Pi wake.

    The release gate's dry run: everything ``exclusion`` proves that does not need the cohort
    retired — the permit's scope over the record and the launch sidecar, the binding, the journal
    continuation and the restart command — read by path while the journal is still the live one,
    and the live cohort captured again and compared with the pinned one. ``source`` is what
    ``restore_sleep`` receives. Nothing is written, leased or signalled. Returns the advanced
    checkpoint the named start would publish and the live cohort. Refusal is ``NativeConflict``.
    """
    from ccbd.interactive_hibernation import record_path
    from ccbd.interactive_hibernation_restart import _permit_in_scope, _read, _sidecar_binding, _sidecar_path
    from terminal_runtime.retained_frame import read_record

    _check(is_continuity(permit), 'pi_scope_mismatch')
    layout, registry = source._layout, source._registry
    rt, spec = registry.get(name), registry.spec_for(name)
    _check(rt is not None and spec is not None and rt.provider == spec.provider == 'pi'
           and rt.project_id == str(layout.project_id) == permit['project_id'], 'pi_scope_mismatch')
    path, sidecar_path = record_path(layout, name), _sidecar_path(layout, name, 'pi')
    saved = read_record(path)
    binding = _sidecar_binding(layout, rt, _read(sidecar_path))
    _check(_permit_in_scope(permit, binding, saved, path, sidecar_path, advancing=True, provider='pi'),
           'pi_scope_mismatch')
    _native(lambda: _binding(binding, saved, permit))
    live = cohort(binding, saved)
    _check(all(live[key] == permit[key] for key in COHORT), 'pi_cohort_changed')
    journal = Path(saved['checkpoint']['session_path'])
    advanced = _native(lambda: _journal(binding, saved, permit, _read_history(str(journal))))
    return dict(checkpoint=advanced, cohort=live)


@contextmanager
def exclusion(binding, saved, permit):
    """Prove the interrupted Pi wake is over, exclude every other writer, and yield its advanced checkpoint.

    Invariant: the caller has proved the permit's scope over ``saved`` and ``binding``, and the
    rebind that publishes the advanced checkpoint runs inside this block, under the exclusion,
    never after it. In order: the binding and cohort identities; the journal, read once through
    a read lease this process holds on its inode and never by path again while the lease is held,
    proven as the sealed archive plus one repeated startup pair and inspected canonically to the
    pinned checkpoint; two scans of ``/proc`` in which the relay, the child and the recorded
    ancestry are provably gone, no live process sits in the child's process group or session, and
    nothing of this user but this process names the wake in its arguments or holds the journal's
    inode open; both private endpoints absent or conclusively refused; and, immediately before
    the checkpoint is yielded, the lease unbroken and the inode, its path and its digest as
    proven. A lease this kernel or filesystem cannot grant, or whose break signal cannot be made
    harmless, refuses rather than proving without exclusion. Refusal is ``NativeConflict``.
    """
    journal = Path(saved['checkpoint']['session_path'])
    canonical, needles = _native(lambda: _opening(binding, saved, permit, journal))
    with _lease(journal) as held:
        yield _native(lambda: _proven(held, journal, binding, saved, permit, canonical, needles))


def _binding(binding, saved, permit) -> None:
    """The permit names exactly this receiptless Pi wake: the launch, the record, the cohort and the boot.

    The launch is a restoring, exactly bound Pi pane terminal whose private editor socket the
    binding holds; the checkpoint's session is the managed session directory's own journal with
    the workspace as its cwd; the record is ``waking``, without receipt, replacement or handoff,
    and its terminal and sleeping pane pid is the pinned relay. The pinned child leads the process
    group and session it was born into; the relay and the child were born inside the permit's
    window, the recorded ancestry before it closed; every identity is on the pinned boot.
    """
    rt, launch, sealed = binding.runtime, binding.launch, saved['checkpoint']
    _check(rt.provider == 'pi' and binding.uses_pane_terminal and launch.get('pi_pane_terminal') is True
           and launch.get('pi_restore_enabled') is True and not launch.get('pi_explicit_session_control')
           and not launch.get('ccb_worker_signature')
           and launch.get('pi_session_id') == permit['session_id'] == sealed['session_id']
           and launch.get('pi_session_path') == sealed['session_path']
           and launch.get('pi_session_dir') == str(binding.sessions)
           and launch.get('pi_residency_socket') == str(binding.editor), 'session_conflict')
    valid, _reason = validate_native_session_binding(session_id=sealed['session_id'],
                                                     session_path=Path(sealed['session_path']),
                                                     work_dir=binding.cwd, session_dir=binding.sessions)
    _check(valid, 'session_conflict')
    lower, upper, relay, child = permit['lower_ticks'], permit['upper_ticks'], permit['relay_pid'], permit['child_pid']
    ancestry = saved.get('ancestry')
    _check(saved.get('phase') == 'waking' and 'wake_receipt' not in saved and 'replacement_binding' not in saved
           and 'handoff_from' not in saved and isinstance(ancestry, list) and bool(ancestry)
           and all(isinstance(item, list) and len(item) == 2 and type(item[0]) is int and item[0] > 1
                   and type(item[1]) is int and 0 < item[1] <= upper
                   and (item[0] != relay or item[1] == permit['relay_ticks']) for item in ancestry)
           and saved.get('terminal_pid') == saved.get('sleep_pane_pid') == relay
           and all(type(permit[key]) is int and permit[key] > 0 for key in COHORT)
           and child > 1 and permit['child_pgid'] == permit['child_sid'] == child
           and 0 < lower <= permit['relay_ticks'] <= upper and lower <= permit['child_ticks'] <= upper
           and permit['boot_id'] == boot_id(), 'pi_identity_unknown')


def _opening(binding, saved, permit, journal):
    """Before the lease: the binding, the journal by path as ``checkpoint`` reads it, and the needles."""
    _binding(binding, saved, permit)
    _check(journal.resolve(strict=True) == journal and journal.parent == binding.sessions and journal.is_file(),
           'session_conflict')
    return (checkpoint({**saved['checkpoint'], 'leaf_id': permit['leaf_id']},
                       work_dir=binding.cwd, session_dir=binding.sessions),
            _needles(binding, saved, permit))


def _proven(held, journal, binding, saved, permit, canonical, needles):
    """Under the lease: the journal through ``held``, the retired cohort, the endpoints, and the recheck."""
    sealed = saved['checkpoint']
    raw, before = _read(held)
    advanced = advanced_checkpoint(raw, sealed, permit)
    _check(advanced == canonical, 'history_changed')  # the leased inode is the journal read by path
    binding.restart_command(advanced)
    identity = (before.st_dev, before.st_ino)
    _check(_names(journal, identity), 'history_changed')
    for _ in range(2):
        _retired(saved, permit, needles, identity)
    from ccbd.interactive_hibernation_restart import _prove_endpoints_closed
    _prove_endpoints_closed(binding.editor)
    _unchanged(held, journal, raw, before, permit)
    return advanced


def _journal(binding, saved, permit, raw) -> dict:
    """``raw`` is the approved continuation, inspects canonically to the pinned checkpoint and resumes exactly."""
    sealed = saved['checkpoint']
    advanced = advanced_checkpoint(raw, sealed, permit)
    _check(advanced == checkpoint(advanced, work_dir=binding.cwd, session_dir=binding.sessions), 'history_changed')
    binding.restart_command(advanced)
    return advanced


def _scan(raw, session_id):
    """``_history_bytes``, its refusals of a partial, malformed or foreign journal named as a changed history."""
    try:
        return _history_bytes(raw, session_id)
    except (ValueError, TypeError, KeyError) as exc:
        raise NativeConflict('history_changed') from exc


def _decode(line: bytes) -> dict:
    try:
        entry = json.loads(line)
    except ValueError as exc:
        raise NativeConflict('history_changed') from exc
    _require(isinstance(entry, dict), 'history_changed')
    return entry


def _checkpoint(raw, sealed) -> dict:
    """The canonical checkpoint of ``raw``: what ``checkpoint`` computes from the journal on disk.

    ``exclusion`` and ``preflight`` prove it equals ``checkpoint``'s own reading of the journal by path.
    """
    revision, leaf = _scan(raw, sealed['session_id'])
    result = dict(session_id=sealed['session_id'], session_path=sealed['session_path'], leaf_id=leaf,
                  revision=revision)
    if all(_decode(line).get('type') in MESSAGE_FREE for line in raw.splitlines()):
        result['empty_journal_bytes'] = len(raw)
    return result


def _needles(binding, saved, permit) -> tuple[bytes, ...]:
    """What no other process of this user may name in its arguments: the session and its journal, the managed
    state and runtime directories, both private endpoints, the record and the launch. Environments are never read."""
    from ccbd.interactive_hibernation import record_path

    launch, sealed = binding.launch, saved['checkpoint']
    texts = {permit['session_id'], sealed['session_path'], permit['launch'], str(binding.editor),
             str(terminal_socket(binding.editor)), *(launch.get(key) for key in NEEDLES)}
    if hasattr(binding, 'layout'):
        texts.add(str(record_path(binding.layout, binding.runtime.agent_name)))
    return tuple(os.fsencode(text) for text in sorted(text for text in texts if isinstance(text, str) and text))


def _retired(saved, permit, needles, identity) -> None:
    """One scan of ``/proc``: the wake's cohort is provably gone and nothing of this user names the wake.

    The relay, the child and every recorded ancestor are gone when their pids are dead, zombies
    or reborn with other start ticks on the pinned boot. No live process of any user may sit in
    the child's process group or session. No other process of this user may carry a needle in its
    arguments, or hold the leased journal inode open under any name, renamed or deleted included;
    descriptors this user may not read belong to no plain descendant of the relay. Every process
    must read back unchanged while examined, and evidence that vanished meanwhile refuses.
    """
    from ccbd.legacy_codex_owner import _process

    _check(boot_id() == permit['boot_id'], 'boot_changed')
    lower, upper, child = permit['lower_ticks'], permit['upper_ticks'], permit['child_pid']
    _check(0 < lower <= upper < time.clock_gettime(time.CLOCK_BOOTTIME) * os.sysconf('SC_CLK_TCK'),
           'pi_window_unknown')
    gone = {permit['relay_pid']: permit['relay_ticks'], child: permit['child_ticks'],
            **{pid: birth for pid, birth in saved['ancestry']}}
    seen = set()
    for directory in Path('/proc').glob('[0-9]*'):
        pid = int(directory.name)
        try:
            proc = _process(directory)
            if proc is None:
                continue  # a zombie keeps its ids but cannot run
            _check(pid not in gone or proc.birth != gone[pid], 'pi_process_alive')
            _check(proc.group != child and proc.session != child, 'pi_group_alive')
            if proc.uid == os.getuid() and pid != os.getpid():
                _unnamed(directory, needles)
                _closed(directory, identity)
            _check(_process(directory) == proc, 'pi_process_changed')
            seen.add(pid)
        except (FileNotFoundError, ProcessLookupError):
            if directory.exists():
                raise NativeConflict('pi_process_changed')
    _check(os.getpid() in seen, 'process_unknown')


def _unnamed(directory, needles) -> None:
    """The arguments of this process carry no needle of the wake. Environments are never read: they hold credentials."""
    try:
        arguments = (directory / 'cmdline').read_bytes()
    except FileNotFoundError:
        return  # gone meanwhile; the next scan decides
    _check(not any(needle in arguments for needle in needles), 'pi_owner_alive')


def _closed(directory, identity) -> None:
    """No descriptor of this process names the leased journal inode, under any path or none."""
    try:
        descriptors = list(os.scandir(directory / 'fd'))
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return
    for descriptor in descriptors:
        try:
            info = os.stat(descriptor.path)
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        _check((info.st_dev, info.st_ino) != identity, 'pi_writer_alive')


def _peer(path) -> int:
    """The same-uid pid serving the Unix socket at ``path``; nothing is sent."""
    with unix_socket.socket(unix_socket.AF_UNIX) as conn:
        conn.settimeout(.5)
        conn.connect(str(path))
        try:
            return transport.peer(conn)
        except PermissionError as exc:
            raise NativeConflict('pi_relay_unknown') from exc


def _names(path, identity) -> bool:
    """``path`` is itself the leased inode, through no symlink."""
    try:
        info = path.lstat()
    except (OSError, ValueError):
        return False
    return stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) == identity


def _read(fd) -> tuple[bytes, os.stat_result]:
    """The whole file through ``fd`` with its identity, the file unchanged across the read."""
    before = os.fstat(fd)
    os.lseek(fd, 0, os.SEEK_SET)
    chunks, total = [], 0
    while chunk := os.read(fd, 1 << 20):
        total += len(chunk)
        _check(total <= _MAX_BYTES, 'history_changed')
        chunks.append(chunk)
    after = os.fstat(fd)
    _check((after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
           == (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns), 'history_changed')
    return b''.join(chunks), after


def _unchanged(held, journal, raw, before, permit) -> None:
    """Immediately before publication: the lease unbroken, the inode, its path and its digest as proven."""
    _check(fcntl.fcntl(held, fcntl.F_GETLEASE) == fcntl.F_RDLCK, 'writer_busy')
    again, after = _read(held)
    _check((after.st_dev, after.st_ino) == (before.st_dev, before.st_ino) and again == raw
           and _names(journal, (after.st_dev, after.st_ino)), 'history_changed')


@contextmanager
def _lease(path: Path):
    """Hold a Linux read lease on ``path``'s inode for the block and yield its descriptor.

    ``F_RDLCK`` on an ``O_RDONLY`` descriptor: other readers are unaffected; every open for
    writing — the one a surviving Pi would need to append — waits for this process to close the
    descriptor, for at most the kernel's lease-break time, and breaks the lease, which then no
    longer excludes; ``F_SETLEASE`` itself fails while any writer holds the file open. Pi has no
    writer-lock protocol, so this is the only enforceable exclusion, and a kernel or filesystem
    without leases refuses. A break signals this process, by default ``SIGIO``; ``_break_signal``
    makes that signal one the kernel ignores, from before the lease is taken until the descriptor
    is closed.
    """
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        _check(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1, 'journal_untrusted')
        with _break_signal(fd):
            try:
                fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_RDLCK)
            except OSError as exc:
                raise NativeConflict('writer_busy' if exc.errno == errno.EAGAIN
                                     else 'exclusion_unsupported') from exc
            try:
                yield fd
            finally:
                with suppress(OSError):
                    fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_UNLCK)
    finally:
        os.close(fd)


@contextmanager
def _break_signal(fd):
    """A lease break signals ``SIGURG``, which the kernel ignores by default, for the block.

    A break signals the lease holder ``SIGIO``, whose default action terminates it, and the
    daemon answers requests off its main thread, where ``signal.signal`` is refused. ``F_SETSIG``
    on the lease's own descriptor names ``SIGURG`` instead, and the earlier signal is restored
    after the lease is released. Without ``F_SETSIG``, or over a ``SIGURG`` disposition that is
    not the kernel's default, the lease is refused before it is taken rather than held under a
    signal that would kill the daemon.
    """
    _check(hasattr(fcntl, 'F_SETSIG') and hasattr(fcntl, 'F_GETSIG')
           and signal.getsignal(signal.SIGURG) == signal.SIG_DFL, 'exclusion_unsupported')
    previous = fcntl.fcntl(fd, fcntl.F_GETSIG)
    fcntl.fcntl(fd, fcntl.F_SETSIG, signal.SIGURG)
    try:
        yield
    finally:
        fcntl.fcntl(fd, fcntl.F_SETSIG, previous)


__all__ = ['COHORT', 'SCHEMA', 'advanced_checkpoint', 'cohort', 'exclusion', 'is_continuity', 'preflight']
