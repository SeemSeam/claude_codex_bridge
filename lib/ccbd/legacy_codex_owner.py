"""One-shot Linux legacy resume: exclude the previous process cohort and Codex writers."""
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import errno
import fcntl
import grp
import os
from pathlib import Path
import pwd
import stat
import time
from uuid import UUID

from provider_backends.residency.native_pane import NativeConflict
from provider_backends.residency.wake_receipt import boot_id


def _check(ok, reason):
    if not ok:
        raise NativeConflict(reason)


@dataclass(frozen=True)
class Process:
    uid: int
    parent: int
    group: int
    session: int
    birth: int
    command: str


def _process(directory):
    raw = (directory / 'stat').read_bytes()
    label, fields = raw.rsplit(b')', 1)
    parts = fields.split()
    if parts[0] in (b'Z', b'X'):
        return None
    return Process(directory.stat().st_uid, int(parts[1]), int(parts[2]), int(parts[3]),
                   int(parts[19]), os.fsdecode(label.split(b'(', 1)[1]))


def _sessions(procs, lower, upper):
    earliest = {}
    for proc in procs.values():
        earliest[proc.session] = min(proc.birth, earliest.get(proc.session, proc.birth))
    for sid in {p.session for p in procs.values() if p.uid == os.getuid()}:
        if earliest[sid] < lower:
            continue
        leader = procs.get(sid)
        if leader is None:
            # A desktop worker may outlive its launcher. Require independent
            # service membership and a system-owned executable for every member.
            for pid, member in procs.items():
                if member.session != sid:
                    continue
                directory = Path('/proc') / str(pid)
                _check(member.birth > upper and member.command in ('kioworker', 'chrome_crashpad'),
                       'legacy_unknown_session')
                scope = (directory / 'cgroup').read_text().strip()
                base = f'0::/user.slice/user-{member.uid}.slice/user@{member.uid}.service/'
                if member.command == 'kioworker':
                    executable = '/usr/lib/x86_64-linux-gnu/libexec/kf6/kioworker'
                    _check(scope == base + 'session.slice/plasma-plasmashell.service', 'legacy_unknown_session')
                else:
                    executable = '/opt/google/chrome/chrome_crashpad_handler'
                    _check(any(p.command == 'bash' and p.birth < lower and p.session == tab
                               and scope == base + f'app.slice/app-org.kde.konsole-{p.parent}.scope/tab({tab}).scope'
                               and Path(f'/proc/{tab}/cgroup').read_text().strip() == scope
                               for tab, p in procs.items()), 'legacy_unknown_session')
                _check(str((directory / 'exe').resolve(strict=True)) == executable
                       and (directory / 'exe').stat().st_uid == 0 and _process(directory) == member,
                       'legacy_unknown_session')
            continue
        _check(leader and leader.session == sid, 'legacy_unknown_session')
        if leader.birth > upper:
            continue
        # These independent terminal and tool-host launches have a still-live
        # parent predating the interrupted wake. Init/adopted children never qualify.
        parent = procs.get(leader.parent)
        _check(parent and parent.birth < lower and parent.uid == leader.uid and
               (parent.command, leader.command) in {('konsole', 'bash'), ('omp', 'python')},
               'legacy_surviving_session')
        exe = Path(os.readlink(f'/proc/{leader.parent}/exe')).name
        _check((parent.command, exe) in {('konsole', 'konsole'), ('omp', 'bun')},
               'legacy_parent_unknown')
        if parent.command == 'omp':
            scope = Path(f'/proc/{leader.parent}/cgroup').read_text()
            _check('/tmux-spawn-' in scope and Path(f'/proc/{sid}/cgroup').read_text() == scope,
                   'legacy_parent_unknown')


def _probe(saved, home, permit, rollout):
    _check(boot_id() == permit['boot_id'], 'boot_changed')
    lower, upper = permit['lower_ticks'], permit['upper_ticks']
    _check(0 < lower < upper < time.clock_gettime(time.CLOCK_BOOTTIME) * os.sysconf('SC_CLK_TCK'),
           'legacy_window_unknown')
    relay = saved['terminal_pid']
    _check(type(relay) is int and relay > 1 and saved['sleep_pane_pid'] == relay
           and saved['phase'] == 'waking' and 'wake_receipt' not in saved and saved['ancestry'],
           'legacy_identity_unknown')
    retired = {relay}
    for pid, birth in saved['ancestry']:
        _check(type(pid) is int and pid > 1 and type(birth) is int and 0 < birth < lower,
               'legacy_identity_unknown')
        retired.add(pid)
    procs = {}
    session = os.fsencode(permit['session_id'])
    for directory in Path('/proc').glob('[0-9]*'):
        pid = int(directory.name)
        try:
            proc = _process(directory)
            if proc is None:
                continue
            _check(pid not in retired, 'legacy_process_alive')
            if proc.uid == os.getuid() and pid != os.getpid():
                argv = (directory / 'cmdline').read_bytes().split(b'\0')
                _check(not any(session in a or os.fsencode(home) in a for a in argv),
                       'legacy_owner_alive')
                if proc.command.startswith(('codex', 'node', 'python', 'bun', 'kioworker', 'chrome_crashpad')):
                    for fd in (directory / 'fd').iterdir():
                        try:
                            link = os.readlink(fd)
                        except FileNotFoundError:
                            continue
                        _check(not link.startswith(str(home) + '/') and link != str(rollout),
                               'legacy_writer_alive')
                _check(_process(directory) == proc, 'legacy_process_changed')
            procs[pid] = proc
        except (FileNotFoundError, ProcessLookupError):
            if directory.exists():
                raise NativeConflict('legacy_process_changed')
    _check(os.getpid() in procs, 'process_unknown')
    _sessions(procs, lower, upper)


def _trusted(path, info):
    uid = os.getuid()
    _check(info.st_uid in (0, uid) and not info.st_mode & 0o002, 'legacy_path_untrusted')
    if info.st_mode & 0o020:
        group = grp.getgrgid(info.st_gid)
        _check(info.st_uid == uid and info.st_gid == os.getgid()
               and all(p.pw_uid == uid for p in pwd.getpwall() if p.pw_gid == group.gr_gid)
               and set(group.gr_mem) <= {pwd.getpwuid(uid).pw_name}, 'legacy_shared_group')
    _check('system.posix_acl_access' not in os.listxattr(path, follow_symlinks=False), 'legacy_acl_unknown')


@contextmanager
def _writers(home, sid):
    locks = home / 'thread-writer-locks'
    for directory in (*reversed(locks.parents), locks):
        info = directory.lstat()
        _check(stat.S_ISDIR(info.st_mode), 'legacy_path_untrusted')
        _trusted(directory, info)
    with ExitStack() as stack:
        base = os.open(locks, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        stack.callback(os.close, base)
        held = [(locks, base)]
        # Codex may unlink old lock files. Hold coordination before opening the UUID file.
        for name in ('.coordination.lock', f'{sid}.lock'):
            fd = os.open(name, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=base)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            _check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid(),
                   'legacy_lock_untrusted')
            _trusted(locks / name, info)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held.append((locks / name, fd))
        for path, fd in held:
            _check(os.path.samestat(path.lstat(), os.fstat(fd)), 'legacy_lock_changed')
        yield


@contextmanager
def legacy_exclusion(saved, sessions_root, permit):
    with ExitStack() as stack:
        try:
            root = Path(sessions_root)
            rollout = Path(saved['checkpoint']['session_path'])
            sid = permit['session_id']
            _check(str(UUID(sid)) == sid == saved['checkpoint']['session_id'] and root.name == 'sessions'
                   and root.resolve(strict=True) == root and rollout.resolve(strict=True) == rollout
                   and rollout.is_relative_to(root) and rollout.is_file(), 'legacy_session_unknown')
            stack.enter_context(_writers(root.parent, sid))
            for _ in range(2):
                _probe(saved, root.parent, permit, rollout)
        except OSError as exc:
            raise NativeConflict('legacy_writer_busy' if exc.errno == errno.EAGAIN else 'legacy_owner_unknown') from exc
        except (ValueError, TypeError, KeyError, IndexError) as exc:
            raise NativeConflict('legacy_identity_unknown') from exc
        yield
