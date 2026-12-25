"""Full-lifecycle smoke of one real CCB project: the official ``ccb_test`` launch, the real daemon, real OMP workers.

Run from the repository root, inside isolated PID, network and mount namespaces with a private ``/tmp`` tmpfs.
The driver refuses anything less and prints this command::

    unshare --user --map-root-user --mount --pid --fork --net --mount-proc --propagation private sh -c 'mount -t tmpfs -o mode=1777,size=512m ccb-worker-fixture /tmp && exec env -i PATH="$PWD/.venv/bin:$PATH" .venv/bin/python test/omp_project_smoke.py --scenario mailbox --mode ondemand'
    # the same command with --scenario keyboard | restart | fault, with --mode auto, and for fault --fault child|ccbd|worker

Each run creates one unique external project (``p.root``) under its own HOME (``p.home``, also ``CCB_SOURCE_HOME``),
private ``TMPDIR``/``XDG_RUNTIME_DIR`` and loopback-only network, and drives it the way a person does, through the
source ``ccb_test`` alone: ``--diagnose``, ``config validate``, ``config approve-commands``, the official start,
``ps``, ``layout status --json``, then ``ask``, ``cancel``, ``pend``, ``restart``, ``reload`` and the normal ``kill``.
Nothing mounts a daemon in-process, tags a pane, writes a session record or changes worker state. The one test-only
addition is the loopback model and its extension that ``omp_project_model.prepare`` names in each Agent's
``startup_args``.

The project is two OMP Agents in one window with the sidebar: ``alpha`` is always the caller under an explicit
``auto`` residency (resident from its launch, asleep once idle, woken by each receipt); ``beta`` is the Agent the
scenarios exercise, ``ondemand`` (cold until its first task or key) or ``auto`` as ``--mode`` selects. The
``[residency]`` table names a short legal period (:data:`TIMING`).

One scenario per run, each on a fresh project: ``keyboard`` and ``mailbox`` (``omp_project_input``), ``restart``
and ``fault`` (``omp_project_recovery``). Whatever happens, the driver ends by attempting the normal ``kill``,
records how it ended and whether anything of the project outlived it, and exits non-zero unless the scenario
passed and that shutdown was clean. The private ``/tmp`` ends with its namespace; the timeline on stdout is the
evidence.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

REPO = Path(__file__).resolve().parents[1]
for _path in (REPO / 'lib', REPO / 'test'):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

SMOKE = 'test/omp_project_smoke.py'
CCB_TEST = REPO / 'ccb_test'
ALPHA, BETA = 'alpha', 'beta'
NAMES = (ALPHA, BETA)
CALLER = ALPHA
ALPHA_MODE = 'auto'
MODES = ('ondemand', 'auto')
SCENARIOS = ('keyboard', 'mailbox', 'restart', 'fault')
FAULTS = ('child', 'ccbd', 'worker')
TIMING = {'idle_s': 5, 'probe_interval_s': 1}  # the legal minimums are 1 and 1
START_S = 180  # the official launch: a new daemon, its tmux server and two workers
KILL_S = 120
DRAIN_S = 10  # how long what the kill released may take to leave the private PID namespace
# How the daemon itself recognizes an Agent's pane: its slot is the Agent's name, under this project and ccbd.
FACTS = ('#{socket_path}|#{pane_id}|#{@ccb_slot}|#{@ccb_role}|#{@ccb_project_id}|#{@ccb_managed_by}'
         '|#{@ccb_agent}|#{pane_dead}')
LIST = '#{pane_id}|#{@ccb_project_id}|#{@ccb_role}|#{@ccb_slot}'
BARE = re.compile(r'[A-Za-z0-9_-]+')


class OwnershipError(RuntimeError):
    """The launch did not give this project what it must own alone: nothing here falls back to another server."""


class ServerGone(OSError):
    """The project's tmux server is not there to be asked: not started, or already stopped."""


class _Tracked(subprocess.Popen):
    """An ``ask`` the scenario owns: the driver, PID 1, never reaps a child its owner still waits for."""
    project = None

    def wait(self, *args, **kwargs):
        code = super().wait(*args, **kwargs)
        self.project._live.discard(self.pid)
        return code

    def __del__(self):
        if self.project is not None:
            self.project._live.discard(self.pid)
        super().__del__()


def alive(pid) -> bool:
    """Whether ``pid`` is a live process: one that has not exited (a zombie has)."""
    try:
        return Path(f'/proc/{int(pid)}/stat').read_text().rpartition(')')[2].split()[0] not in ('Z', 'X')
    except (OSError, IndexError, ValueError):
        return False


def descendants(pid) -> set[int]:
    return {int(child) for path in Path(f'/proc/{int(pid)}/task').glob('*/children') for child in path.read_text().split()}


def command(args='--scenario mailbox --mode ondemand') -> str:
    """The exact invocation a run requires, from the repository root: isolation first, then the smoke."""
    from omp_worker_fixture import TMPFS_SOURCE
    return ('unshare --user --map-root-user --mount --pid --fork --net --mount-proc --propagation private '
            f'sh -c \'mount -t tmpfs -o mode=1777,size=512m {TMPFS_SOURCE} /tmp && '
            f'exec env -i PATH="$PWD/.venv/bin:$PATH" .venv/bin/python {SMOKE} {args}\'')


def guard() -> None:
    """Refuse anything less than the private namespaces of :func:`command`; bring the loopback up for the model."""
    from omp_worker_fixture import loopback_up, namespace_only_loopback, private_mounts
    problems = []
    if os.getpid() != 1:
        problems.append('not PID 1 of a PID namespace')
    if not namespace_only_loopback():
        problems.append('the network namespace has an interface other than lo')
    if not private_mounts():
        problems.append('mounts are not private or /tmp is not the private tmpfs')
    if problems:
        raise SystemExit('; '.join(problems) + '. Run exactly:\n  ' + command('<this smoke>'))
    loopback_up()


def _inline(mapping: dict) -> str:
    """A ``str -> str`` mapping as the TOML inline table the Agent's ``env`` is written as."""
    return '{ ' + ', '.join(
        f'{key if BARE.fullmatch(key) else json.dumps(key)} = {json.dumps(str(value))}' for key, value in mapping.items()
    ) + ' }'


def _json(text: str) -> dict:
    try:
        value = json.loads(text or '')
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _fields(text: str) -> dict:
    """The ``key: value`` lines of one CLI answer: the first value of a key, repeated keys as a list."""
    found: dict = {}
    for line in (text or '').splitlines():
        key, separator, value = line.partition(': ')
        if not separator:
            continue
        if key not in found:
            found[key] = value
        elif isinstance(found[key], list):
            found[key].append(value)
        else:
            found[key] = [found[key], value]
    return found


def _tail(text: str | None, width: int = 600) -> str:
    return (text or '').strip()[-width:]


class Project:
    """One isolated CCB project and every operation its scenarios make on it through the real CLI."""

    names = NAMES
    caller = CALLER

    def __init__(self, mode: str, *, fault: str | None = None, timeout: float = 900):
        from storage.paths import PathLayout
        self.mode, self.fault = mode, fault
        self.timing = dict(TIMING)
        self.start_at = time.monotonic()
        self.deadline = self.start_at + timeout
        self.base = Path(tempfile.mkdtemp(prefix='p-')).resolve()  # made before TMPDIR moves below it
        self.home, self.root, self.tmp, self.xdg_run = (self.base / name for name in ('home', 'proj', 'tmp', 'run'))
        for directory in (self.home, self.root):
            directory.mkdir()
        for directory in (self.tmp, self.xdg_run):  # sockets and lock files live here: this project's alone
            directory.mkdir(mode=0o700)
        (self.root / '.ccb').mkdir()
        self.paths = PathLayout(self.root)
        self._enter()
        self.loop = self.model = self.agent_env = self.agent_args = None  # omp_project_model.prepare sets these
        self.sock = self.ccbd_socket = None  # verified by start()
        self.layout: dict = {}
        self.panes: dict[str, str] = {}
        self.checked: dict[str, float] = {}
        self.shutdown: dict | None = None
        self._lock = threading.Lock()
        self._live: set[int] = set()

    def _enter(self):
        """The whole environment of this driver and of every CLI child: no inherited state, nothing shared."""
        path = os.environ.get('PATH', '')
        os.environ.clear()
        os.environ.update(
            PATH=path, HOME=str(self.home), CCB_SOURCE_HOME=str(self.home), LANG='C.UTF-8', TERM='xterm-256color',
            TMPDIR=str(self.tmp), TMUX_TMPDIR=str(self.tmp), XDG_RUNTIME_DIR=str(self.xdg_run),
            XDG_STATE_HOME=str(self.home / '.local' / 'state'), CCB_TEST_ROOTS=str(self.base), CCB_NO_ATTACH='1',
            CCB_WATCH_POLL_INTERVAL_S='0.1', PYTHONDONTWRITEBYTECODE='1', NO_UPDATE_NOTIFIER='1')
        os.chdir(self.root)

    # -- the timeline ------------------------------------------------------------------------------

    def log(self, label, **fields) -> None:
        print(json.dumps(dict(t=round(time.monotonic() - self.start_at, 2), event=label, **fields),
                         ensure_ascii=False, default=str), flush=True)

    @staticmethod
    def safe(read, *args):
        """A diagnostic read: a dead pane or a gone daemon is reported, never raised."""
        try:
            return read(*args)
        except Exception as error:
            return f'<{type(error).__name__}>'

    def wait(self, label, fn, timeout=25):
        """The first truthy value of ``fn``; the ledger must stay accounted for throughout, and a read that
        meets something gone (a pane, a child, the daemon) is tried again, not failed."""
        from ccbd.socket_client import CcbdClientError
        end = min(time.monotonic() + timeout, self.deadline)
        while time.monotonic() < end:
            self._reap()
            if self.loop is not None:
                self.loop.check()
            try:
                value = fn()
            except (OSError, LookupError, subprocess.CalledProcessError, CcbdClientError):
                value = None
            if value:
                self.log(label)
                return value
            time.sleep(.05)
        self.log('timeout', where=label, at_deadline=time.monotonic() >= self.deadline)
        raise TimeoutError(label)

    # -- the real CLI --------------------------------------------------------------------------------

    def _argv(self, args, leading=()) -> list[str]:
        return [sys.executable, str(CCB_TEST), *leading, '--project', str(self.root), *args]

    def _spawn(self, argv) -> _Tracked:
        """One CLI child, created and registered together so the reaper never takes it for an orphan."""
        with self._lock:
            process = _Tracked(argv, cwd=self.root, env=dict(os.environ), stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            process.project = self
            self._live.add(process.pid)
        return process

    def run(self, *args, timeout=20, leading=()):
        """``ccb_test --project <root> <args>`` from the project directory, waited for; the result is returned,
        never raised on. Only a run past ``timeout`` raises, its CLI killed."""
        process = self._spawn(self._argv(args, leading))
        try:
            out, err = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            out, err = process.communicate()
            raise subprocess.TimeoutExpired(process.args, timeout, output=out, stderr=err)
        except BaseException:
            process.kill()
            process.wait()
            raise
        return subprocess.CompletedProcess(process.args, process.returncode, out, err)

    def ask(self, target, text, *options) -> _Tracked:
        """The real ask CLI with ``alpha`` the caller, through the CLI's own ``from <sender>`` route. It returns
        once the daemon took the message: ``communicate()`` then holds ``accepted job=<id> target=<target>``."""
        process = self._spawn(self._argv(['ask', *options, target, 'from', self.caller, '--', text]))
        self.log('ask', target=target, pid=process.pid)
        return process

    def client(self):
        from ccbd.socket_client import CcbdClient
        if self.ccbd_socket is None:
            raise ServerGone('the project ccbd socket is not verified: start() the project first')
        return CcbdClient(self.ccbd_socket, timeout_s=10)

    def job(self, job_id) -> dict:
        """One job as the daemon holds it: the payload ``pend <job_id>`` prints."""
        return self.client().get(job_id)

    def queue(self, name='all') -> dict:
        """A mailbox as the daemon holds it: the payload ``queue <name> --detail`` prints."""
        return self.client().queue(name, detail=True)

    def residency(self, action, agent=None) -> dict:
        """The memory panel's own request (``status``, ``sleep``, ``wake``) to the project daemon, the one op
        ``config ui`` posts; ``{'status': 'unreachable'}`` while no daemon answers."""
        if self.ccbd_socket is None or not self.mounted():
            return {'status': 'unreachable', 'reason': 'NotMounted', 'agents': []}
        from ccbd.socket_client import CcbdClientError
        payload = {'action': action} if agent is None else {'action': action, 'agent': agent}
        try:
            return self.client().request('project_residency', payload)
        except CcbdClientError as error:
            return {'status': 'unreachable', 'reason': type(error).__name__, 'agents': []}

    def state(self, name) -> dict:
        """The Agent's row of the residency panel: mode, state, reason and how its last manual operation ended."""
        answer = self.residency('status')
        if answer['status'] == 'unreachable':
            return {'name': name, 'state': 'unreachable', 'error': answer['reason']}
        return next((row for row in answer['agents'] if row.get('name') == name), {'name': name, 'state': 'unknown'})

    # -- what the project owns -----------------------------------------------------------------------

    def layout_status(self) -> dict:
        result = self.run('layout', 'status', '--json', timeout=30)
        layout = _json(result.stdout)
        if not layout:
            raise RuntimeError(f'layout status exited {result.returncode}: {_tail(result.stderr, 400)}')
        self.layout = layout
        return layout

    def lease(self) -> dict:
        try:
            return json.loads(self.paths.ccbd_lease_path.read_bytes())
        except (OSError, ValueError):
            return {}

    def mounted(self) -> bool:
        """The lease still names a mounted daemon, whatever became of the process: only the kill releases it."""
        return self.lease().get('mount_state') not in (None, 'unmounted')

    def checkpoint(self, name) -> dict | None:
        """The daemon's hibernation record of ``name`` as it is on disk; ``None`` while ``name`` never hibernated."""
        try:
            return json.loads((self.paths.agent_dir(name) / 'hibernation.json').read_bytes())
        except (OSError, ValueError):
            return None

    @staticmethod
    def start_ticks(pid) -> int:
        """The kernel start time of a live ``pid`` (/proc/<pid>/stat field 22): what tells a reused pid apart."""
        fields = Path(f'/proc/{int(pid)}/stat').read_text().rpartition(')')[2].split()
        if fields[0] in ('Z', 'X'):
            raise ProcessLookupError(pid)
        return int(fields[19])

    def tmux(self, *args) -> str:
        """One operation on the project's own tmux server: the socket ``layout status --json`` names, verified
        private. Never a default server, and never a server this call would start."""
        if self.sock is None:
            raise ServerGone('the project tmux socket is not verified: start() the project first')
        try:
            present = stat.S_ISSOCK(self.sock.stat().st_mode)
        except OSError:
            present = False
        if not present:
            raise ServerGone(f'the project tmux server is not running on {self.sock}')
        return subprocess.check_output(['tmux', '-f', '/dev/null', '-S', str(self.sock), *map(str, args)],
                                       cwd=self.root, text=True, timeout=4).strip()

    def pane(self, name) -> str:
        """The pane id of ``name``'s Agent as the daemon reports it; a pane the project replaced is looked up again."""
        pane, checked = self.panes.get(name), self.checked.get(name, 0)
        if pane is not None and time.monotonic() - checked < .5:
            return pane
        if pane is not None and self.safe(self.tmux, 'display-message', '-p', '-t', pane, '#{pane_dead}') == '0':
            self.checked[name] = time.monotonic()
            return pane
        self.panes = {agent['agent']: agent['pane_id'] for window in self.layout_status().get('windows') or ()
                      for agent in window.get('agents') or () if agent.get('pane_id')}
        if name not in self.panes:
            raise LookupError(f'{name} has no pane on the project server')
        self.checked[name] = time.monotonic()
        return self.panes[name]

    def frame(self, name) -> tuple[str, ...]:
        """The pane's visible text, line by line, as its terminal shows it now."""
        return tuple(line.rstrip() for line in self.tmux('capture-pane', '-p', '-t', self.pane(name)).splitlines())

    def identity(self, name) -> dict:
        """Who owns ``name``'s pane now: the pane, its worker (the pane's own process), the worker's one native
        child, the session the hibernation record seals, and the worker's kernel start time."""
        pane = self.pane(name)
        worker, birth = None, None
        try:
            pid, dead = self.tmux('display-message', '-p', '-t', pane, '#{pane_pid}|#{pane_dead}').split('|')
            if dead == '0' and pid.isdigit():
                worker, birth = int(pid), self.start_ticks(int(pid))
        except (OSError, subprocess.CalledProcessError):
            worker, birth = None, None
        children = descendants(worker) if worker else set()
        saved = (self.checkpoint(name) or {}).get('checkpoint') or {}
        return dict(pane=pane, worker=worker, child=int(next(iter(children))) if len(children) == 1 else None,
                    session=saved.get('session_id'), birth=birth)

    def processes(self) -> list[dict]:
        """Every process of the private PID namespace: the proof of what a stop left behind."""
        found = []
        for entry in Path('/proc').iterdir():
            if not entry.name.isdigit():
                continue
            try:
                text = (entry / 'stat').read_text()
                cmd = (entry / 'cmdline').read_bytes().decode('utf-8', 'replace').split('\0')
            except OSError:
                continue  # it left between the two reads
            fields = text.rpartition(')')[2].split()
            found.append(dict(pid=int(entry.name), ppid=int(fields[1]), state=fields[0], birth=int(fields[19]),
                              comm=text[text.index('(') + 1:text.rindex(')')], cmd=[part for part in cmd if part][:8],
                              cwd=self.safe(os.readlink, entry / 'cwd')))
        return found

    def leftover(self) -> list[dict]:
        """What still runs in the namespace besides this driver; a process that only exited does not count."""
        return [row for row in self.processes() if row['pid'] != os.getpid() and row['state'] not in ('Z', 'X')]

    def ccbd_log(self, lines=40) -> list[str]:
        try:
            return (self.paths.ccbd_dir / 'ccbd.stderr.log').read_text(errors='replace').splitlines()[-lines:]
        except OSError:
            return []

    # -- lifecycle -----------------------------------------------------------------------------------

    def config_text(self) -> str:
        agents = []
        for name in self.names:
            env = {'CCB_RESIDENCY': self.mode if name == BETA else ALPHA_MODE, **self.agent_env[name]}
            args = [*self.agent_args[name], '--model', self.model]
            agents += ['', f'[agents.{name}]', 'env = ' + _inline(env),
                       'startup_args = [' + ', '.join(json.dumps(arg) for arg in args) + ']']
        return '\n'.join([
            'version = 2', 'entry_window = "main"', '', '[windows]', 'main = "alpha:omp,beta:omp"', '',
            '[ui.sidebar]', 'agents_height = "50%"', 'comms_height = "15%"', 'tips_height = "35%"', '',
            '[residency]', *(f'{key} = {value}' for key, value in self.timing.items()), *agents]) + '\n'

    def write_config(self) -> None:
        missing = [key for key in ('model', 'agent_env', 'agent_args') if getattr(self, key, None) is None]
        if missing:
            raise RuntimeError('omp_project_model.prepare must set ' + ', '.join(f'p.{key}' for key in missing))
        self.paths.config_path.write_text(self.config_text())
        self.log('config written', path=str(self.paths.config_path), model=self.model, beta=self.mode)

    def _private(self, path, what: str) -> Path:
        """A socket the project owns alone: under the private run directory, and a socket that is there."""
        path = Path(path or '')
        if not path.is_relative_to(self.base):
            raise OwnershipError(f'the {what} {path} lies outside the private run directory')
        try:
            present = stat.S_ISSOCK(path.stat().st_mode)
        except OSError:
            present = False
        if not present:
            raise OwnershipError(f'the {what} {path} is not there')
        return path

    def _verify(self) -> None:
        """Ownership of the launch: the daemon's lease, its tmux server, and each Agent's pane tagged for this
        project alone. Anything else stops the run here."""
        layout = self.layout
        namespace = layout.get('namespace') or {}
        sock = self.sock = self._private(namespace.get('tmux_socket_path'), 'tmux socket')  # tmux() addresses it from here
        lease = self.lease()
        ccbd = self._private(lease.get('socket_path'), 'ccbd socket')
        pid = int(lease.get('ccbd_pid') or 0)
        argv = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0') if alive(pid) else []
        if not argv or not any(part.endswith(b'ccbd/main.py') for part in argv) or str(self.root).encode() not in argv:
            raise OwnershipError(f'the lease pid {pid} is not a daemon of this project')
        agents = {agent['agent']: agent for window in layout.get('windows') or () for agent in window.get('agents') or ()}
        panes, server = {}, None
        for name in self.names:
            pane = agents.get(name, {}).get('pane_id')
            if not pane:
                raise OwnershipError(f'layout status names no pane for {name}')
            socket, pane_id, slot, role, project, managed, agent, dead = self.tmux(
                'display-message', '-p', '-t', pane, FACTS).split('|')
            if (socket, pane_id, slot, role, project, managed, dead) != (
                    str(sock), pane, name, 'agent', layout['project_id'], 'ccbd', '0'):
                raise OwnershipError(f'the pane of {name} is not this project\'s own live Agent pane: '
                                     f'slot={slot} role={role} project={project} managed_by={managed} dead={dead}')
            panes[name] = pane
            server = int(self.tmux('display-message', '-p', '-t', pane, '#{pid}'))
        for row in self.tmux('list-panes', '-a', '-F', LIST).splitlines():
            if row.split('|')[1] not in ('', layout['project_id']):
                raise OwnershipError(f'a pane of another project is on the project server: {row}')
        if not alive(server) or not Path(f'/proc/{server}/cmdline').read_bytes().startswith(b'tmux'):
            raise OwnershipError('the project server is not a live tmux')
        self.ccbd_socket, self.panes = ccbd, panes
        self.checked = {name: time.monotonic() for name in panes}
        self.log('project mounted', project_id=layout['project_id'], ccbd_pid=pid, tmux_pid=server,
                 tmux_socket=str(sock), ccbd_socket=str(ccbd), generation=lease.get('generation'), panes=panes,
                 session=namespace.get('tmux_session_name'), observed=layout.get('observed'))

    def start(self) -> None:
        """The official launch in order; it stops the run when the ownership of the launch does not hold."""
        diagnose = self.run(leading=('--diagnose',))
        allowed = diagnose.returncode == 0 and 'allowed_source_test_project: yes' in diagnose.stdout
        self.log('start.diagnose', rc=diagnose.returncode, allowed=allowed,
                 lines=diagnose.stdout.strip().splitlines()[-4:], stderr=_tail(diagnose.stderr, 300))
        if not allowed:
            raise OwnershipError('ccb_test --diagnose does not allow this project as a source-test project')
        check = self.run('config', 'validate', '--json')
        payload = _json(check.stdout)
        valid = (check.returncode == 0 and payload.get('config_status') == 'valid'
                 and set(payload.get('agent_names') or ()) == set(self.names))
        self.log('start.validate', rc=check.returncode, status=payload.get('config_status'),
                 agents=payload.get('agent_names'), errors=payload.get('errors'), stderr=_tail(check.stderr, 400))
        if not valid:
            raise OwnershipError('config validate refused the project')
        approve = self.run('config', 'approve-commands')
        self.log('start.approve', rc=approve.returncode, status=_fields(approve.stdout).get('approval_status'),
                 stderr=_tail(approve.stderr, 400))
        if approve.returncode != 0:
            raise OwnershipError('config approve-commands failed')
        launch = self.run(timeout=START_S)
        answer = _fields(launch.stdout)
        self.log('start.launch', rc=launch.returncode, status=answer.get('start_status'), agents=answer.get('agents'),
                 daemon_started=answer.get('ccbd_started'), socket=answer.get('socket_path'), stderr=_tail(launch.stderr))
        if launch.returncode != 0 or answer.get('start_status') != 'ok':
            self.log('start.daemon', tail=self.ccbd_log())
            raise OwnershipError(f'the official start exited {launch.returncode}')
        ps = self.run('ps')
        self.log('start.ps', rc=ps.returncode, lines=ps.stdout.strip().splitlines()[:6], stderr=_tail(ps.stderr, 300))
        layout = self.layout_status()
        if layout.get('layout_status') != 'ok' or layout.get('ccbd_state') != 'mounted':
            raise OwnershipError(f'layout status: {layout.get("layout_status")} ccbd {layout.get("ccbd_state")}')
        self._verify()
        if Path(answer.get('socket_path') or '').resolve() != self.ccbd_socket.resolve():
            raise OwnershipError('the start and the lease name different ccbd sockets')
        self.log('start.workers', rows=[self.state(name) for name in self.names])

    def _forget(self) -> None:
        self.sock = self.ccbd_socket = None
        self.panes, self.checked = {}, {}

    def _stop_provider_cache(self, process) -> None:
        """End an independently supervised cache belonging to this private test namespace only."""
        if os.getpid() != 1 or not process['cmd'] or process['cmd'][-1] != '__omp_worker_daemon':
            return
        home = next((self.root / '.ccb/agents' / name / 'provider-state/omp/home' for name in self.names
                     if str(self.root / '.ccb/agents' / name / 'provider-state/omp/home/.omp/run/daemon')
                     == process['cwd']), None)
        if home is None or not home.resolve().is_relative_to(self.base):
            return
        pid = process['pid']
        proc = Path(f'/proc/{pid}')
        fd = os.pidfd_open(pid)
        try:
            if (self.start_ticks(pid) != process['birth'] or os.readlink(proc / 'cwd') != process['cwd']
                    or proc.joinpath('cmdline').read_bytes().rstrip(b'\0').split(b'\0')[-1] != b'__omp_worker_daemon'):
                return
            signal.pidfd_send_signal(fd, signal.SIGTERM)
            self.log('stop.provider_cache', pid=pid, signal='SIGTERM')
        finally:
            os.close(fd)

    def _drain(self) -> list[dict]:
        """What the kill released, given ``DRAIN_S`` to leave the namespace: what remains is the evidence."""
        end = time.monotonic() + DRAIN_S
        while True:
            self._reap()
            left = self.leftover()
            if not left or time.monotonic() > end:
                return left
            time.sleep(.2)

    def stop(self):
        """The normal ``kill``, never forced; attempted whenever the lease still names a mounted daemon. The
        result is returned with how the shutdown ended, ``None`` when there was nothing mounted to stop."""
        lease = self.lease()
        if not self.mounted():
            self.log('stop', mount_state=lease.get('mount_state'), action='nothing mounted')
            self._forget()
            return None
        self.log('stop.begin', ccbd_pid=lease.get('ccbd_pid'), generation=lease.get('generation'))
        try:
            result = self.run('kill', timeout=KILL_S)
        except subprocess.TimeoutExpired as error:
            result = subprocess.CompletedProcess(self._argv(['kill']), -1, error.stdout,
                                                 f'{error.stderr or ""}\nkill timed out')
        answer = _fields(result.stdout)
        left = self._drain()
        if left and result.returncode == 0 and answer.get('state') == 'unmounted' and answer.get('forced') == 'false':
            for process in left:
                self.safe(self._stop_provider_cache, process)
            left = self._drain()
        self.shutdown = dict(rc=result.returncode, kill_status=answer.get('kill_status'), state=answer.get('state'),
                             forced=answer.get('forced'), actions=answer.get('kill_action') or [],
                             warnings=answer.get('kill_warning') or [], mount_state=self.lease().get('mount_state'),
                             leftover=left, stderr=_tail(result.stderr, 400))
        self.log('stop.kill', **self.shutdown)
        self._forget()
        return result

    def _reap(self) -> None:
        """PID 1 here: a process the CLI left behind is buried once its owner is gone; never a child a
        scenario still holds."""
        with self._lock:
            while True:
                try:
                    info = os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                except ChildProcessError:
                    return
                if info is None or info.si_pid == 0 or info.si_pid in self._live:
                    return
                os.waitpid(info.si_pid, os.WNOHANG)

    def diagnose(self) -> None:
        """Why a run ended: the ledger, both rows and identities, the tail of both panes, the daemon, what runs."""
        from omp_project_model import observe
        report = getattr(self.loop, 'report', None)
        self.log('diagnose.ledger', report=report() if callable(report) else None)
        for name in self.names:
            self.log('diagnose.agent', name=name, row=self.safe(self.state, name),
                     identity=self.safe(self.identity, name), native=self.safe(observe, self, name),
                     queue=self.safe(self.queue, name), checkpoint=self.safe(self.checkpoint, name),
                     tail=self.safe(lambda: self.frame(name)[-12:]))
        self.log('diagnose.layout', ccbd_state=self.layout.get('ccbd_state'), namespace=self.layout.get('namespace'),
                 agents=[{key: agent.get(key) for key in ('agent', 'pane_id', 'runtime_state', 'pane_state')}
                         for window in self.layout.get('windows') or () for agent in window.get('agents') or ()],
                 lease=self.lease())
        self.log('diagnose.daemon', tail=self.ccbd_log(30))
        self.log('diagnose.processes', processes=self.processes())


def scenario(project, name: str) -> None:
    """One scenario on the mounted project; a scenario module is loaded only when it runs."""
    if name in ('keyboard', 'mailbox'):
        import omp_project_input
        getattr(omp_project_input, name)(project)
    else:
        import omp_project_recovery
        getattr(omp_project_recovery, name)(project)


def drive(name: str, mode: str, fault: str | None, timeout: float) -> int:
    """One isolated project from its launch to its shutdown; 0 only when the scenario passed and the normal
    ``kill`` ended clean with nothing left behind."""
    import omp_project_model
    project = Project(mode, fault=fault, timeout=timeout)
    project.log('project', scenario=name, mode=mode, fault=fault, timing=project.timing, root=str(project.root),
                home=str(project.home), base=str(project.base), pid=os.getpid())
    provider, failure = None, None
    try:
        provider = omp_project_model.prepare(project)
        project.write_config()
        project.start()
        scenario(project, name)
    except BaseException as error:  # the shutdown below is owed whatever ended the scenario
        failure = error
        project.log('scenario failed', error=type(error).__name__, detail=str(error)[:2000])
        project.safe(project.diagnose)
    finally:
        try:
            project.stop()
        except Exception as error:  # the one attempt is owed even when the CLI itself is gone
            project.log('stop failed', error=type(error).__name__, detail=str(error)[:500])
        if provider is not None:
            try:
                provider.close()
            except Exception as error:
                project.log('provider close failed', error=type(error).__name__)
    if project.loop is not None:
        project.log('ledger', model=project.safe(project.loop.counts), turns=len(getattr(project.loop, 'turns', ())),
                    report=project.safe(project.loop.report))
    shutdown = project.shutdown or {}
    clean = (shutdown.get('rc') == 0 and shutdown.get('kill_status') == 'ok' and shutdown.get('state') == 'unmounted'
             and shutdown.get('forced') == 'false' and not shutdown.get('leftover'))
    passed = failure is None and clean
    project.log('result', passed=passed, scenario=name, mode=mode, fault=fault, shutdown_clean=clean,
                error=None if failure is None else f'{type(failure).__name__}: {str(failure)[:300]}')
    return 0 if passed else 1


def _interrupt(*_) -> None:
    raise KeyboardInterrupt


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0], epilog='run exactly:\n  ' + command('<options>'))
    parser.add_argument('--scenario', choices=SCENARIOS, required=True, help='one scenario per run, on a fresh project')
    parser.add_argument('--mode', choices=MODES, default='ondemand', help="beta's residency mode (alpha is always auto)")
    parser.add_argument('--fault', choices=FAULTS,
                        help='fault scenario only: one fault instead of all three in the order child, ccbd, worker')
    parser.add_argument('--timeout', type=float, default=900, help='seconds the whole run may take')
    args = parser.parse_args(argv)
    guard()
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):  # PID 1 ignores a signal nothing answers
        signal.signal(number, _interrupt)
    return drive(args.scenario, args.mode, args.fault, args.timeout)


if __name__ == '__main__':
    raise SystemExit(main())
