"""The isolated rig of the OMP worker smokes: one project, the real launcher, the real daemon, one loopback model.

``omp_worker_smoke.py`` and ``omp_worker_keyboard_smoke.py`` run a :class:`Fixture` only under the isolation
:func:`isolated_run` requires: PID 1 of a PID namespace whose only interface is the loopback, and a private
mount namespace whose ``/tmp`` is the tmpfs ``TMPFS_SOURCE`` that :func:`command` mounts (PID and network
namespaces do not isolate the filesystem sockets under ``/tmp``). Under that, :func:`enter` scrubs the
environment to a temporary HOME. The project root is a temporary directory; its private tmux server, the
daemon mounted over it, the OMP worker panes the registered launcher starts and the loopback :class:`Provider`
are everything a run touches: no installed CCB, existing project, provider credential or native session is
read or changed. The rig's tmux is always ``-f /dev/null -S <absolute private socket>``, and a daemon whose
own tmux base differs is refused: nothing here falls back to a default server or cleans up a foreign one.

The only addition to a real launch is one test-only extension file, passed the way a smoke's own
``startup_args`` go: the loopback provider, a passive observer (the editor's SHA-256, idle state, session
and terminal size of the native child) and one registered hold tool. Production extensions and bridges
are neither modified nor mocked.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import uuid

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'lib'))
sys.path.insert(0, str(REPO / 'test'))

from omp_fixture_classifier import Ledger, Provider, anchor_of, content_text, without_reminders  # noqa: E402

OMP_CONFIG = 'startup:\n  setupWizard: false\n  checkUpdate: false\n'
TMPFS_SOURCE = 'ccb-worker-fixture'  # the source name of the private /tmp tmpfs a run requires
CALLER, WORKER = 'alpha', 'beta'
# What selects each worker mode in an Agent's env: the M5 contract (eager, then resident), or the policy.
MODES = {'legacy': {'CCB_OMP_WORKER': '1'}, 'ondemand': {'CCB_RESIDENCY': 'ondemand'}, 'auto': {'CCB_RESIDENCY': 'auto'}}
HELD_S = 45  # seconds the native hold tool waits for the rig
PASTE, PASTE_END = '1b5b3230307e', '1b5b3230317e'  # ESC [ 2 0 0 ~ and ESC [ 2 0 1 ~: bracketed paste, as bytes
ESC_W = ('1b57',)  # Alt+Shift+W as a terminal sends it: ESC then W, in one write

EXTENSION = '''import { mkdirSync, existsSync, renameSync, writeFileSync } from "node:fs";
import { createHash } from "node:crypto";

export default function (pi: any) {
  const actor = process.env.CCB_CALLER_ACTOR || "";
  // The loopback model of the isolated smoke, registered for this actor alone.
  pi.registerProvider("loopback", { baseUrl: "http://127.0.0.1:PORT/" + actor + "/v1", apiKey: "local",
    api: "openai-complet", models: [{ id: "fixture", name: "Fixture", reasoning: false, input: ["text"],
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 }, contextWindow: 32768, maxTokens: 512 }] });

  // A passive observer of the native editor and session, and one registered tool the model may hold.
  // Both write below the rig's own directory, which the launch names; without it nothing is written.
  const root = process.env.CCB_FIXTURE_DIR || "";
  const dir = root + "/" + actor;
  const observation = dir + "/observation.json", held = dir + "/held", release = dir + "/release";
  let context: any = null;
  let timer: ReturnType<typeof setInterval> | null = null;
  const observe = () => {
    if (!root || !context) return;
    try {
      const value = { idle: context.isIdle(), pending: context.hasPendingMessages?.() ?? null,
        draft_sha256: createHash("sha256").update(context.ui.getEditorText()).digest("hex"),
        session_id: context.sessionManager.getSessionId(), session_file: context.sessionManager.getSessionFile(),
        columns: process.stdout.columns ?? 0, rows: process.stdout.rows ?? 0, pid: process.pid };
      writeFileSync(observation + ".tmp", JSON.stringify(value));
      renameSync(observation + ".tmp", observation);
    } catch (error) { try { writeFileSync(observation + ".error", String(error)); } catch {} }
  };
  pi.on("session_start", async (_event: any, ctx: any) => {
    context = ctx;
    if (!root) return;
    mkdirSync(dir, { recursive: true });
    if (timer) clearInterval(timer);
    timer = setInterval(observe, 40);
    timer.unref();
  });
  pi.on("session_shutdown", async () => { if (timer) clearInterval(timer); });
  pi.registerTool({ name: "ccb_fixture_hold", label: "Local fixture hold", loadMode: "essential",
    description: "Wait for the isolated smoke controller", parameters: pi.zod.object({ fixture_marker: pi.zod.string() }),
    async execute(_id: any, params: any, _update: any, _ctx: any, abort: any) {
      if (!root) throw new Error("The fixture directory is not configured");
      writeFileSync(held, String(params?.fixture_marker ?? ""));
      const until = Date.now() + HELD_MS;
      while (!existsSync(release)) {
        if (abort?.aborted || Date.now() > until) throw new Error("Local fixture hold timed out/aborted");
        await new Promise((resolve) => setTimeout(resolve, 30));
      }
      return { content: [{ type: "text", text: "Local fixture hold released" }], details: {} };
    },
  });
}
'''.replace('HELD_MS', str(HELD_S * 1000))


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def records(path) -> list[dict]:
    """Complete JSON lines of an append-only log; a trailing partial write is not a record yet."""
    path = Path(path)
    if not path.exists():
        return []
    lines = path.read_text().splitlines(keepends=True)
    return [json.loads(line) for line in lines if line.endswith('\n') and line.strip()]

def namespace_only_loopback() -> bool:
    """/proc/net/dev of this network namespace names the loopback and nothing else."""
    # /sys/class/net may still show the host interfaces; /proc/net/dev belongs to the namespace.
    interfaces = [line.split(':')[0].strip() for line in Path('/proc/net/dev').read_text().splitlines()[2:]]
    return all(name == 'lo' for name in interfaces)


def private_mounts(info: str | None = None) -> bool:
    """No mount of this mount namespace propagates to or from another, and ``/tmp`` is this run's own tmpfs.

    Decided from ``/proc/self/mountinfo`` alone, whose lines read
    ``ID parent major:minor root mountpoint options [shared:N | master:N ...] - type source superoptions``.
    """
    if info is None:
        try:
            info = Path('/proc/self/mountinfo').read_text()
        except OSError:
            return False
    own = False
    for line in info.splitlines():
        left, separator, right = line.partition(' - ')
        fields, tail = left.split(), right.split()
        if not separator or len(fields) < 6 or len(tail) < 2:
            continue
        if any(field.startswith(('shared:', 'master:')) for field in fields[6:]):
            return False
        own |= fields[4] == '/tmp' and tail[0] == 'tmpfs' and tail[1] == TMPFS_SOURCE
    return own


def command(smoke='test/omp_worker_keyboard_smoke.py') -> str:
    """The exact invocation a run requires, from the repository root: isolation first, then the smoke."""
    return ('unshare --user --map-root-user --mount --pid --fork --net --mount-proc --propagation private '
            f'sh -c \'mount -t tmpfs -o mode=1777,size=512m {TMPFS_SOURCE} /tmp && '
            f'exec env -i PATH="$PATH" CCB_FIXTURE_KEEP="${{XDG_RUNTIME_DIR:-}}" .venv/bin/python {smoke}\'')


def kept_location(root: Path) -> Path | None:
    """Where ``--keep`` can leave the project once the namespace is gone: a host directory the command names.

    The project lives in the private ``/tmp`` tmpfs, which ends with its mount namespace. Only a directory
    outside it, named by ``CCB_FIXTURE_KEEP`` and writable here, keeps anything for later inspection.
    """
    named = os.environ.get('CCB_FIXTURE_KEEP', '').strip()
    if not named:
        return None
    base = Path(named).resolve()
    if base == Path('/tmp') or base.is_relative_to('/tmp') or not os.access(base, os.W_OK):
        return None
    return base / root.name


def keep_project(root: Path, location: Path | None) -> str:
    """Copy the kept project to where it survives, sockets excepted; say where it is, or why it is gone."""
    if location is None:
        return f'{root} (inside the private /tmp tmpfs, gone with its namespace: name a host directory in CCB_FIXTURE_KEEP to keep it)'
    try:
        shutil.copytree(root, location, symlinks=True, dirs_exist_ok=True, ignore=lambda directory, names: [
            name for name in names if (Path(directory) / name).is_socket() or (Path(directory) / name).is_fifo()])
    except OSError as error:
        return f'{location} incomplete: {error}'
    return str(location)


def loopback_up():
    """A fresh network namespace starts with lo down; 127.0.0.1 needs it up."""
    import fcntl
    import socket
    import struct
    request = lambda flags: struct.pack('16sH14s', b'lo', flags, b'\0' * 14)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        flags = struct.unpack('16sH14s', fcntl.ioctl(sock, 0x8913, request(0)))[1]  # SIOCGIFFLAGS
        if not flags & 1:  # IFF_UP
            fcntl.ioctl(sock, 0x8914, request(flags | 1))  # SIOCSIFFLAGS


def enter(root: Path):
    """Scrub the environment to what a run needs, under the temporary HOME."""
    path = os.environ['PATH']
    os.environ.clear()
    os.environ.update(PATH=path, HOME=str(root), LANG='C.UTF-8', TERM='xterm-256color', TMPDIR=str(root),
                      TMUX_TMPDIR=str(root), XDG_RUNTIME_DIR=str(root), PYTHONDONTWRITEBYTECODE='1', NO_UPDATE_NOTIFIER='1')
    os.chdir(root)


def memory(pid):
    lines = Path(f'/proc/{pid}/smaps_rollup').read_text().splitlines()
    return tuple(int(next(line for line in lines if line.startswith(key)).split()[1]) for key in ('Pss:', 'SwapPss:'))


def descendants(pid) -> set[str]:
    return {child for path in Path(f'/proc/{pid}/task').glob('*/children') for child in path.read_text().split()}


def tree(pid):
    children = descendants(pid)
    return tuple(map(sum, zip(memory(pid), *(tree(child) for child in children))))


def isolated_run(smoke, argv=None):
    """``smoke(root, loop).run()`` as PID 1 of the isolated namespaces; ``smoke(home, None).adopt(state)`` in a replacement.

    Refused unless PID, network and mount isolation hold and ``/tmp`` is the private tmpfs of :func:`command`.
    The temporary project is removed at the end unless ``--keep`` keeps it and names it in the output.
    """
    parser = argparse.ArgumentParser(description=(smoke.__doc__ or __doc__).split('\n')[0])
    parser.add_argument('--replacement', help=argparse.SUPPRESS)  # internal: state the parent wrote
    parser.add_argument('--keep', action='store_true', help='keep the temporary project root')
    args = parser.parse_args(argv)
    if (not namespace_only_loopback() or not private_mounts()
            or not (os.getpid() == 1 or (args.replacement and os.getppid() == 1))):
        raise SystemExit('requires isolated PID, network and mount namespaces; run exactly:\n  ' + command('<this smoke>'))
    loopback_up()
    loop = Ledger()
    provider = Provider(loop).start()
    try:
        if args.replacement:
            # Strict: a child of the PID-1 parent, in its namespace, for the state it wrote inside the isolated HOME.
            state, home = Path(args.replacement).resolve(), Path(os.environ.get('HOME') or '').resolve()
            if os.getppid() != 1 or state.parent != home or not home.name.startswith('w-'):
                raise SystemExit('replacement requires the isolated parent, its HOME and a state file inside it')
            fixture = smoke(home, None)
            try:
                fixture.adopt(json.loads(state.read_text()))
            finally:
                fixture.unmount()  # the panes, the tmux server and the records stay: the parent mounts again
            return
        root = Path(tempfile.mkdtemp(prefix='w-')).resolve()
        keep = kept_location(root)  # read while the inherited environment is still intact
        try:
            enter(root)
            smoke(root, loop).run()
        finally:
            if args.keep:
                print('kept project root', keep_project(root, keep), flush=True)
            else:
                shutil.rmtree(root, ignore_errors=True)
    finally:
        provider.close()


class Fixture:
    """One isolated CCBD project: its panes, its mounted daemon, and every observation the smokes make."""

    script = Path(__file__)  # the smoke a replacement daemon runs; each smoke names its own file

    def __init__(self, root, loop, *, modes=None, idle=.65):
        self.root, self.loop = Path(root), loop
        self.modes = dict(modes or {CALLER: 'legacy', WORKER: 'legacy'})
        self.names = tuple(self.modes)
        self.idle = idle
        self.sock = str(self.root / 'test.sock')
        self.base = ['tmux', '-f', '/dev/null', '-S', self.sock]  # the daemon's own tmux base: never a default server
        self.fx = self.root / 'fixture'  # each actor's observer, hold and release files
        self.panes, self.owners, self.events, self.launches = {}, {}, {}, {}
        self.sessions, self.seen, self.calls, self.acks, self.wakes, self.mem = {}, set(), [], [], [], []
        self.app = self.thread = self.client = self.workers = None
        self.start = time.monotonic()

    # -- observation --------------------------------------------------------------

    def tmux(self, *args):
        """One operation on the private server, with the base the daemon itself uses."""
        return subprocess.check_output([*self.base, *args], cwd=self.root, text=True, timeout=4).strip()

    def stage(self, label):
        print(round(time.monotonic() - self.start, 2), label, flush=True)

    def wait(self, label, test, timeout=18):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.loop is not None:
                self.loop.check()  # an unaccounted model request fails here, with its structure
            value = test()
            if value:
                self.stage(label)
                return value
            time.sleep(.04)
        self.diagnose(label)
        raise TimeoutError(label)

    @staticmethod
    def safe(read, *args):
        """A diagnostic read: a dead pane or a gone private server is reported, never raised."""
        try:
            return read(*args)
        except Exception as error:
            return f'<{type(error).__name__}>'

    def diagnose(self, label):
        """Why a wait ended: residency and job states, the worker's own status, the native observer, the pane.

        Every read is best effort: a dead pane or a gone tmux server must not hide the failure being diagnosed.
        """
        print('TIMEOUT', label, flush=True)
        if self.loop is not None:
            print(self.loop.report(), flush=True)
        if self.app is None:
            return
        d = self.app.dispatcher
        for n in self.names:
            try:
                worker, rt = d._residency._workers.get(n), d._registry.get(n)
                jobs = {}
                for job in d._job_store.list_agent(n):
                    jobs[job.status.value] = jobs.get(job.status.value, 0) + 1
                observation = d._residency.observation_for(n)
                print(n, 'residency', (worker.summary['residency_state'], worker.summary.get('residency_reason')) if worker else None,
                      'runtime', None if rt is None else (rt.state, rt.health, rt.pane_state, rt.desired_state, rt.queue_depth),
                      'observation', {key: observation.get(key) for key in ('reason', 'detail')}, 'jobs', jobs,
                      'children', self.safe(lambda: len(self.children(n)) if n in self.owners else None),
                      'worker', self.safe(self.worker_status, n), flush=True)
                if n in self.owners:
                    print(n, 'native', self.safe(self.native, n),
                          'events', self.safe(lambda: [row.get('type') for row in records(self.events[n])[-8:]])
                          if n in self.events else [],
                          'pane', self.safe(lambda: self.frame(n)[-12:]), flush=True)
            except Exception as error:
                print(n, 'diagnosis incomplete', type(error).__name__, error, flush=True)
        print('executor', self.safe(d._residency._executor.stats), flush=True)

    def state(self, n) -> str:
        return self.workers[n].summary['residency_state']

    def reason(self, n):
        return self.workers[n].summary.get('residency_reason')

    def children(self, n) -> set[str]:
        return descendants(self.owners[n])

    def checkpoint(self, n):
        """The daemon's hibernation record of ``n`` as it is on disk; ``None`` while ``n`` never hibernated."""
        try:
            return json.loads(self.workers[n].path.read_text())
        except FileNotFoundError:
            return None

    def worker_status(self, n):
        """The worker's own status, asked as its daemon asks it from inside the daemon process."""
        from ccbd.services.dispatcher_runtime.residency_runtime import workers
        try:
            answer = workers.Binding(self.app.dispatcher, n).call('status')
        except Exception as exc:
            return dict(refused=str(exc) if isinstance(exc, workers.Blocked) else type(exc).__name__)
        probe = answer.get('probe')
        return dict(phase=answer.get('phase'), child=answer.get('child'), refused=answer.get('error'),
                    probe=None if not isinstance(probe, dict) else
                    {key: probe.get(key) for key in ('state', 'reason', 'interactive', 'input_epoch', 'editor_busy')})

    def probe(self, n) -> dict:
        """The worker's native probe as the daemon reads it: ``{}`` while it cannot answer."""
        answer = self.worker_status(n)
        return answer.get('probe') or {}

    def native(self, n) -> dict:
        """The observer's last sample: idle, the editor's hash, the session and the terminal of the live child."""
        try:
            return json.loads((self.fx / n / 'observation.json').read_text())
        except (OSError, ValueError):
            return {}

    def child(self, n) -> int:
        """The pid of the native child; exactly one while the worker is resident."""
        children = self.children(n)
        assert len(children) == 1, f'{n} has {len(children)} native children'
        return int(next(iter(children)))

    def sample(self, n) -> dict:
        """The observer's last sample of the child that is live now; ``{}`` until that child has reported."""
        children, native = self.children(n), self.native(n)
        return native if len(children) == 1 and str(children[0]) == str(native.get('pid')) else {}

    def draft(self, n):
        """The SHA-256 of the live child's editor text; ``None`` while no live child has reported."""
        return self.sample(n).get('draft_sha256')

    def frame(self, n) -> tuple[str, ...]:
        """The pane's visible text, line by line, as its terminal shows it now."""
        return tuple(line.rstrip() for line in self.tmux('capture-pane', '-p', '-t', self.panes[n]).splitlines())

    def visible(self, n, text) -> bool:
        return any(text in line for line in self.frame(n))

    def live_frame(self, n, timeout=30) -> tuple[str, ...]:
        """The last frame shown while ``n`` is still resident: the frame a cooperative sleep has to retain."""
        last, deadline = self.frame(n), time.monotonic() + timeout
        while self.state(n) == 'resident':
            if time.monotonic() > deadline:
                self.diagnose(f'{n} never left the resident state')
                raise TimeoutError(f'{n} never left the resident state')
            time.sleep(.03)
            last = self.frame(n)
        return last

    def events_since(self, n, offset) -> list[dict]:
        """The completion events of ``n`` appended since ``offset`` bytes."""
        with self.events[n].open('rb') as stream:
            stream.seek(offset)
            return [json.loads(row) for row in stream if row.strip()]

    def session_text(self, n, role) -> list[str]:
        """The text of every message entry of ``role`` in the native session, in order."""
        native = self.native(n)
        return [without_reminders(content_text(entry['message'].get('content')))
                for entry in records(native.get('session_file', '/nonexistent'))
                if entry.get('type') == 'message' and entry.get('message', {}).get('role') == role]

    # -- the keyboard ------------------------------------------------------------------

    def type(self, n, text):
        """Type text the way a terminal sends it: literal UTF-8 in one tmux write."""
        self.tmux('send-keys', '-t', self.panes[n], '-l', text)

    def press(self, n, key):
        """One named key, as tmux renders it for the pane: Enter, BSpace, Escape, ..."""
        self.tmux('send-keys', '-t', self.panes[n], key)

    def raw(self, n, *hexes):
        """Exact bytes, each argument one tmux write: ``1b57`` is Alt+Shift+W as a terminal sends it."""
        for value in hexes:
            self.tmux('send-keys', '-t', self.panes[n], '-H', value)

    def resize(self, n, width, height):
        """Resize the pane's terminal; the native child's terminal is expected to follow."""
        self.tmux('resize-window', '-t', n, '-x', str(width), '-y', str(height))
        self.wait(f'{n} terminal {width}x{height}',
                  lambda: (self.sample(n).get('columns'), self.sample(n).get('rows')) == (width, height), timeout=8)

    def arm_tool(self, n):
        """Make the native hold tool wait again."""
        for name in ('held', 'release'):
            (self.fx / n / name).unlink(missing_ok=True)

    def release_tool(self, n, marker):
        """Prove the native tool ran with the model's arguments, then let it return."""
        held = self.fx / n / 'held'
        self.wait('native tool held', lambda: held.exists() and held.read_text() == marker)
        (self.fx / n / 'release').write_text('release')

    def manual(self, action, n) -> dict:
        """A panel sleep or wake through the daemon's own RPC; the panel row is how it ended."""
        answer = self.client.request('project_residency', {'action': action, 'agent': n})
        assert answer.get('status') == 'accepted', answer

        def ended():
            rows = self.client.request('project_residency', {'action': 'status'})['agents']
            row = next((row for row in rows if row['name'] == n), {})
            return row if row.get('last_action') == action and not row.get('pending') else None

        return self.wait(f'manual {action} of {n} ended', ended, timeout=45)

    def set_idle(self, n, seconds):
        """How long the daemon lets ``n`` stay idle before it hibernates the worker."""
        self.workers[n].idle_s = seconds

    # -- project configuration and launches -----------------------------------------------

    def environment(self):
        """What the daemon, the ask CLI and the launchers read here; a replacement sets it again before its daemon.

        Nothing inherited may steer tmux to another server: the socket is this rig's own by absolute path, and
        the daemon's tmux base is exactly the rig's.
        """
        for key in ('TMUX', 'TMUX_PANE', 'CCB_TMUX_SOCKET', 'CCB_TMUX_CONFIG'):
            os.environ.pop(key, None)
        os.environ.update(TMPDIR=str(self.root), TMUX_TMPDIR=str(self.root), CCB_TMUX_SOCKET_PATH=self.sock,
                          CCB_TMUX_CONFIG='/dev/null', CCB_CCBD_IDLE_FULL_HEARTBEAT_INTERVAL_S='0.1',
                          CCB_TEST_ROOTS=str(self.root), CCB_SOURCE_ALLOWED_ROOTS=str(self.root))

    def settings(self, n):
        """Agent ``env`` and ``startup_args``: the worker mode under test, the fixture's directory, its extension."""
        env = dict(MODES[self.modes[n]], CCB_FIXTURE_DIR=str(self.fx))
        return env, ['--extension', str(self.root / 'local.ts'), '--model', 'loopback/fixture']

    def write_config(self):
        (self.root / 'local.ts').write_text(EXTENSION.replace('PORT', str(self.loop.port)))
        lines = ['cmd; ' + ','.join(f'{n}:omp' for n in self.names)]
        for n in self.names:
            env, args = self.settings(n)
            lines += ['', f'[agents.{n}]',
                      'env = { ' + ', '.join(f'{key} = "{value}"' for key, value in env.items()) + ' }',
                      'startup_args = [' + ', '.join(json.dumps(arg) for arg in args) + ']']
            (self.fx / n).mkdir(parents=True, exist_ok=True)
        (self.root / '.ccb').mkdir(exist_ok=True)
        (self.root / '.ccb/ccb.config').write_text('\n'.join(lines) + '\n')
        from project_command_trust import approve_project_commands
        approve_project_commands(self.root)

    def launch(self, n):
        """Start one worker through the real launcher's own command, then attach it as a mounted runtime."""
        from provider_backends.omp.launcher import build_runtime_launcher
        from provider_core.pathing import session_filename_for_agent
        app, root = self.app, self.root
        paths = app.paths
        context = SimpleNamespace(paths=paths, project=SimpleNamespace(project_root=root, project_id=app.project_id))
        spec = app.registry.spec_for(n)
        plan = SimpleNamespace(workspace_path=root)
        runtime = paths.agent_provider_runtime_dir(n, 'omp')
        launch = uuid.uuid4().hex
        launcher = build_runtime_launcher()
        prepared = launcher.prepare_launch_context(context, spec, plan, runtime, {})
        agent = Path(prepared['omp_home']) / '.omp/agent'
        agent.mkdir(parents=True, exist_ok=True)
        (agent / 'config.yml').write_text(OMP_CONFIG)
        cmd = launcher.build_start_cmd(SimpleNamespace(restore=False), spec, runtime, launch, prepared)
        assert 'worker.py' in cmd and 'collab_runtime' not in cmd
        self.events[n] = Path(prepared['omp_completion_event_log'])
        pane = self.tmux('new-session', '-d', '-P', '-F', '#{pane_id}', '-s', n, '-x', '100', '-y', '30',
                         '-c', str(root), cmd)
        self.panes[n] = pane
        self.launches[n] = launch
        for key, value in dict(agent=n, project_id=app.project_id, session_id=launch, managed_by='ccbd', slot=n).items():
            self.tmux('set-option', '-p', '-t', pane, '@ccb_' + key, value)
        self.owners[n] = int(self.tmux('display-message', '-p', '-t', pane, '#{pane_pid}'))
        payload = launcher.build_session_payload(context, spec, plan, runtime, root, pane, n, cmd, launch, prepared)
        payload.update(active=True, tmux_socket_path=self.sock, ccb_managed_by='ccb', ccb_slot=n)
        session = paths.ccb_dir / session_filename_for_agent('omp', n)
        session.write_text(json.dumps(payload))
        rt = app.runtime_service.attach(agent_name=n, provider='omp', workspace_path=str(root), fresh_launch=True,
            runtime_ref='tmux:' + pane, session_ref=str(session), session_file=str(session),
            session_id=payload.get('omp_session_id'), runtime_root=str(runtime), managed_by='ccbd',
            backend_type=spec.runtime_mode.value, terminal_backend='tmux', pane_id=pane, active_pane_id=pane,
            tmux_socket_path=self.sock, pane_state='alive', health='healthy', binding_source='provider-session')
        app.runtime_service.patch_runtime_state(rt, desired_state='mounted')
        self.stage(f'launched {n} ({self.modes[n]} worker)')

    # -- lifecycle ------------------------------------------------------------------------

    def mount(self):
        from ccbd.app import CcbdApp
        from ccbd.socket_client import CcbdClient, CcbdClientError
        self.environment()  # before any daemon exists, in a replacement too
        self.app = CcbdApp(self.root)
        controller = getattr(self.app, 'project_namespace', None)
        backend = getattr(controller, '_backend_factory')(socket_path=self.sock)  # the daemon's selected backend
        actual = list(backend._tmux_base())
        assert actual == self.base, ('the daemon would not address the private tmux server', actual)
        if not self.panes:
            for n in self.names:
                self.launch(n)
        coord = self.app.dispatcher._residency
        coord._summary_interval_s = .15
        self.workers = coord._workers
        assert set(self.workers) == set(self.names), sorted(set(self.names) ^ set(self.workers))
        for worker in self.workers.values():
            worker.idle_s, worker.probe_interval = self.idle, .2
        self.thread = threading.Thread(target=self.app.serve_forever, kwargs={'poll_interval': .04}, daemon=True)
        self.thread.start()
        self.client = CcbdClient(self.app.paths.ccbd_socket_path)

        def ready():
            try:
                return self.client.ping('ccbd')['diagnostics']['startup_stage'] == 'mounted'
            except (CcbdClientError, OSError, KeyError):
                return False

        self.wait('mounted', ready)
        self.assert_private_server()
        self.wait('workers observed', lambda: all(self.state(n) != 'unknown' for n in self.names), timeout=30)

    def unmount(self):
        if self.thread:
            self.app.request_shutdown()
            self.thread.join(5)
            assert not self.thread.is_alive()
            self.thread = None

    def cleanup(self):
        """End what outlives the daemon: the private tmux server and its panes, and nothing else that may run."""
        subprocess.run([*self.base, 'kill-server'], capture_output=True, timeout=3)  # a missing server is no error

    def assert_private_server(self):
        """Every pane is on the private server, owned by its worker and tagged with its launch; the runtimes bind to it."""
        for n in self.names:
            rt = self.app.registry.get(n)
            assert rt is not None and rt.tmux_socket_path == self.sock, 'a runtime is not bound to the private socket'
            fmt = ('#{socket_path}|#{pane_pid}|#{@ccb_agent}|#{@ccb_project_id}|#{@ccb_session_id}'
                   '|#{@ccb_managed_by}')
            socket, pid, *tags = self.tmux('display-message', '-p', '-t', self.panes[n], fmt).split('|')
            assert socket == self.sock and int(pid) == self.owners[n], 'a pane is not on the private server'
            assert tags == [n, self.app.project_id, self.launches[n], 'ccbd'], 'a pane lost its launch tags'

    def ask(self, token, *, caller=CALLER, target=WORKER):
        """The real ask CLI, as ``caller`` asks ``target`` through the project's socket."""
        started = time.monotonic()
        result = subprocess.run([sys.executable, str(REPO / 'bin/ask.py'), target, '--', token],
                                cwd=self.root, env=dict(os.environ, CCB_CALLER_ACTOR=caller), timeout=20,
                                capture_output=True, text=True, stdin=subprocess.DEVNULL)  # ask.py reads a non-tty stdin
        if result.returncode:
            raise RuntimeError(f'isolated CLI failed: {result.returncode}')
        self.acks.append(time.monotonic() - started)
        return started

    # -- proofs of the mailbox ----------------------------------------------------------------

    def sleep_proof(self, names=None):
        """Every named worker rests, keeps its native session and left no child behind."""
        names = names or self.names
        self.wait('hibernated ' + ','.join(names), lambda: all(self.state(n) == 'hibernated' for n in names))
        for n in names:
            saved = json.loads(self.workers[n].path.read_text())
            cp = saved['checkpoint']
            assert self.sessions.setdefault(n, cp['session_id']) == cp['session_id']
            assert saved['previous'] not in self.seen
            self.seen.add(saved['previous'])
            assert int(self.tmux('display-message', '-p', '-t', self.panes[n], '#{pane_pid}')) == self.owners[n]
            assert 'hibernated' in json.dumps(self.client.queue(n, detail=True))
            for _ in range(10):
                assert self.state(n) == 'hibernated'
            assert not self.children(n)
        return {n: tree(self.owners[n]) for n in names}

    def mailbox_round(self, count, *, caller=CALLER, target=WORKER):
        """``count`` concurrent asks: one native request each, in order, then a receipt for each."""
        loop, d = self.loop, self.app.dispatcher
        self.set_idle(target, self.idle)
        before = len(loop.history(target, 'task'))
        tokens = [uuid.uuid4().hex for _ in range(count)]
        turns = [loop.expect(target, token) for token in tokens]
        with ThreadPoolExecutor(count) as pool:
            starts = list(pool.map(self.ask, tokens))
        self.wait('native request', lambda: turns[0].state == 'open')
        self.wakes.append(turns[0].primary.at - min(starts))
        live = tree(self.owners[target])
        from provider_backends.omp.worker import process
        child, = descendants(self.owners[target])
        born = process(int(child))[1]
        time.sleep(self.idle + .2)  # longer than the idle time: a busy worker must not hibernate
        assert self.workers[target].summary['residency_state'] == 'resident', 'a busy worker left the resident state'
        assert len(loop.history(target, 'task')) == before + 1, 'more than one task ran at once'
        for turn in turns:
            self.wait('task reached the model', lambda: turn.state == 'open')
            assert [other.number for other in loop.open_turns(target)] == [turn.number], 'more than one task ran at once'
            turn.release.set()
        sleeping = self.sleep_proof()
        assert not Path(f'/proc/{child}').exists() or process(int(child))[1] != born
        self.mem.append((live, sleeping[target]))
        jobs = [j for j in d._job_store.list_agent(target) if j.request.body in tokens]
        unique = {j.job_id: d.get(j.job_id) for j in jobs}
        assert len(unique) == count and all(j.status.value == 'completed' for j in unique.values())
        order = [j.request.body for j in unique.values()]
        actual = loop.history(target, 'task')[before:]
        assert len(actual) == count, (len(actual), count, loop.report())
        for item, token in zip(actual, order):
            last = item.prompt
            assert anchor_of(last.text) and token in last.text and item.turn.marker == token, 'a request carried the wrong task'
            assert all(seen in item.shape.raw for seen in self.calls), 'earlier tasks left the model context'
            self.calls.append(token)
        replies = {j.job_id: d.get(j.job_id) for j in d._job_store.list_agent(caller)}
        assert len(replies) == len(self.calls) and all(j.status.value == 'completed' for j in replies.values())
        cp = json.loads(self.workers[caller].path.read_text())['checkpoint']
        received = [e for e in records(cp['session_path']) if e.get('customType') == 'ccb-reply']
        assert len(received) == len(self.calls) == len({e['details']['delivery_id'] for e in received})
        assert all('local confirmation' in e['content'] for e in received)
        self.stage(f'{count} task(s): execution, original session, caller receipt, no replay')

    def cancel_scenario(self, *, caller=CALLER, target=WORKER):
        """A cancelled task closes its model stream, ends no other worker and leaves no receipt."""
        self.set_idle(target, self.idle)
        loop, d = self.loop, self.app.dispatcher
        loop.cancelling, loop.disconnected = True, threading.Event()
        before = len(loop.history(target, 'task'))
        event_offset = self.events[target].stat().st_size
        caller_record = self.workers[caller].path.read_bytes()
        token = uuid.uuid4().hex
        turn = loop.expect(target, token)
        self.ask(token)
        self.wait('cancellable request', lambda: turn.state == 'open')
        job = d.latest_for_agent(target)
        assert job.request.body == token and job.status.value == 'running'
        self.client.cancel(job.job_id)
        assert d.get(job.job_id).status.value == 'cancelled'
        self.wait('native stream cancelled', loop.disconnected.is_set, timeout=8)
        assert len(loop.history(target, 'task')) == before + 1 and turn.state == 'aborted'
        loop.cancelling = False
        self.wait('cancelled worker asleep', lambda: self.state(target) == 'hibernated')
        saved = json.loads(self.workers[target].path.read_text())
        cp = saved['checkpoint']
        assert self.sessions.setdefault(target, cp['session_id']) == cp['session_id'] and saved['previous'] not in self.seen
        self.seen.add(saved['previous'])
        assert not self.children(target) and self.workers[caller].path.read_bytes() == caller_record
        with self.events[target].open('rb') as stream:
            stream.seek(event_offset)
            assert sum(json.loads(row)['type'] == 'agent_end' for row in stream) == 1
        self.mailbox_round(1)
        assert len(loop.history(target, 'task')) == before + 2 and d.get(job.job_id).status.value == 'cancelled'
        self.stage('post-cancel ask and receipt verified')

    def wrong_session(self, *, target=WORKER, other=CALLER) -> bytes:
        """Only the disposable record is changed: a foreign checkpoint claims nothing. The record is returned as it was."""
        worker, loop = self.workers[target], self.loop
        self.set_idle(target, self.idle)
        self.wait(f'{target} resting', lambda: self.state(target) == 'hibernated')
        before = len(loop.history(target, 'task'))
        token = uuid.uuid4().hex
        turn = loop.expect(target, token)
        original = worker.path.read_bytes()
        saved = json.loads(original)
        saved['checkpoint']['session_id'] = self.sessions.get(other, 'f' * 32)
        assert saved['checkpoint']['session_id'] != self.sessions.get(target)
        worker.path.write_text(json.dumps(saved))
        self.ask(token)
        self.wait('wrong session blocked', lambda: self.state(target) == 'wake_blocked')
        d = self.app.dispatcher
        job = d.latest_for_agent(target)
        assert job.request.body == token
        from ccbd.services.dispatcher_runtime.residency_runtime.demand import scan_demand
        scan = scan_demand(d, target)
        assert job.status.value == 'accepted' and not scan.active_job_id
        assert scan.head.job_id == job.job_id and scan.head.status == 'queued'
        assert all(j.status.value == 'accepted' for j in d._job_store.list_agent(target) if j.job_id == job.job_id)
        self.stage('unclaimed queue head')
        assert not self.children(target) and len(loop.history(target, 'task')) == before
        self.client.cancel(job.job_id)
        assert d.get(job.job_id).status.value == 'cancelled'
        loop.abandon(turn, 'a foreign checkpoint: the queue head was never claimed')
        self.stage('wrong checkpoint refused without a native request')
        return original

    # -- a separate daemon over the same panes ------------------------------------------------

    def replacement(self, **cycle):
        """Run ``adopt_cycle`` in a separate OS process: only tmux, durable records and the provider survive.

        The parent is unmounted while it runs and mounted again afterwards over the same panes.
        """
        generation = {n: json.loads(self.workers[n].path.read_text())['binding']['daemon'] for n in self.names}
        state = self.root / 'replacement.json'
        state.write_text(json.dumps(dict(owners=self.owners, panes=self.panes, launches=self.launches,
                                         events={n: str(path) for n, path in self.events.items()},
                                         sessions=self.sessions, **cycle)))
        self.unmount()
        try:
            result = subprocess.run([sys.executable, str(self.script), '--replacement', str(state)],
                                    cwd=self.root, timeout=150)
            assert result.returncode == 0, f'the replacement daemon exited {result.returncode}'
        finally:
            self.mount()
        for n, worker in self.workers.items():
            saved = json.loads(worker.path.read_text())
            assert saved['binding']['daemon'] > generation[n]
            assert saved['checkpoint']['session_id'] == self.sessions[n]
            assert saved['previous'] not in self.seen
            self.seen.add(saved['previous'])

    def adopt(self, state):
        """The replacement daemon: mount over the running panes, then what the smoke's ``adopt_cycle`` proves."""
        self.owners, self.panes, self.launches = state['owners'], state['panes'], state['launches']
        self.events = {n: Path(path) for n, path in state['events'].items()}
        self.sessions = state['sessions']
        self.mount()
        self.adopt_cycle(state)

    def adopt_cycle(self, state):
        raise NotImplementedError
