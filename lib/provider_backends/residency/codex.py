"""Codex residency driver over a worker-owned ``codex app-server --listen stdio://``.

The wire contract was read from codex-cli 0.175.0 ``app-server
generate-json-schema``: newline JSON-RPC on the child's stdio; ``initialize``
then the ``initialized`` notification; ``thread/start`` / ``thread/resume`` /
``thread/read`` for session identity and native history; ``turn/start`` and
``turn/interrupt`` for tasks, whose result arrives as ``turn/completed``.
A mailbox worker answers no interactive server request: approvals and every
other server request are refused with the native "deny and interrupt" decision,
so a pending approval fails the task instead of hanging.
"""
from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import threading
import time

CLIENT = {'name': 'ccb-residency-codex', 'version': '1'}
OPTION_KEYS = frozenset({'provider', 'actor', 'cwd', 'home', 'state_dir', 'argv', 'env'})
EXECUTABLES = frozenset({'codex', 'codex.js'})
# Startup arguments `codex app-server` accepts; anything else is refused.
THREAD_OPTIONS = {'-m': 'model', '--model': 'model', '-s': 'sandbox', '--sandbox': 'sandbox',
                  '-a': 'approvalPolicy', '--ask-for-approval': 'approvalPolicy'}
THREAD_VALUES = {'sandbox': frozenset({'read-only', 'workspace-write', 'danger-full-access'}),
                 'approvalPolicy': frozenset({'untrusted', 'on-request', 'never'})}
SERVER_OPTIONS = frozenset({'-c', '--config', '--enable', '--disable'})
THREAD_STATUSES = frozenset({'notLoaded', 'idle', 'systemError', 'active'})
ACTIVE_FLAGS = {'waitingOnApproval': 'waiting_on_approval', 'waitingOnUserInput': 'waiting_on_user_input'}
FINAL_STATUSES = frozenset({'completed', 'interrupted', 'failed'})
# Native refusals. "cancel" and "abort" deny the request and interrupt the turn.
REFUSALS = {
    'item/commandExecution/requestApproval': {'decision': 'cancel'},
    'item/fileChange/requestApproval': {'decision': 'cancel'},
    'item/permissions/requestApproval': {'permissions': {}},
    'item/tool/call': {'success': False, 'errorMessage': 'interactive tools are unavailable'},
    'mcpServer/elicitation/request': {'action': 'cancel'},
    'execCommandApproval': {'decision': 'abort'},
    'applyPatchApproval': {'decision': 'abort'},
}
UNANSWERED = frozenset({'item/tool/requestUserInput', 'account/chatgptAuthTokens/refresh', 'attestation/generate'})
RPC_TIMEOUT = 120.0
HANDSHAKE_TIMEOUT = 20.0
STOP_TIMEOUT = 30.0
EXIT_TIMEOUT = 10.0
JOIN_TIMEOUT = 5.0
KEPT_TURNS = 8


class DriverError(RuntimeError):
    """The driver cannot honour a call; the caller treats the task as failed."""


class NotOpen(DriverError):
    pass


class ProtocolError(DriverError):
    pass


class SessionMismatch(DriverError):
    pass


class RpcError(DriverError):
    def __init__(self, code: int, message: str) -> None:
        self.code = code
        super().__init__(f'codex app-server error {code}: {message}')


class TurnFailed(DriverError):
    pass


class Cancelled(DriverError):
    pass


class InteractionRequired(DriverError):
    """The server asked for input no worker can give; ``method`` names that request."""

    def __init__(self, method: str) -> None:
        super().__init__('interaction_required')
        self.method = method


def _text(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{name} must be a non-empty string')
    return value


def _directory(value, name):
    if not isinstance(value, str) or not os.path.isabs(value) or not os.path.isdir(value):
        raise ValueError(f'{name} must be an existing absolute directory')
    return os.path.realpath(value)


def _field(value, key):
    result = value.get(key) if isinstance(value, dict) else None
    if result is None:
        raise ProtocolError(f'response_missing_{key}')
    return result


def _turn(value, statuses):
    if (not isinstance(value, dict) or not isinstance(value.get('id'), str) or not value['id']
            or value.get('status') not in statuses):
        raise ProtocolError('turn_payload_invalid')
    return value


def _status(value):
    status, flags = value.get('status'), None
    if isinstance(status, dict):
        flags = status.get('activeFlags', [])
    if (not isinstance(status, dict) or status.get('type') not in THREAD_STATUSES
            or not isinstance(flags, list) or not all(isinstance(flag, str) for flag in flags)):
        raise ProtocolError('thread_status_unknown')
    return status


def _checkpoint(checkpoint):
    if not isinstance(checkpoint, dict):
        raise ValueError('checkpoint must be a dictionary with session_id and revision')
    return (_text(checkpoint.get('session_id'), 'checkpoint session_id'),
            _text(checkpoint.get('revision'), 'checkpoint revision'))


# Regenerated on every reload: item ids, the view a read used and lifecycle times.
_VOLATILE = frozenset({'id', 'itemsView', 'startedAt', 'completedAt', 'startedAtMs', 'completedAtMs', 'durationMs'})


def _durable(value):
    """A history record without what a reload regenerates; every other field is evidence."""
    if isinstance(value, dict):
        return {key: _durable(item) for key, item in value.items() if key not in _VOLATILE}
    if isinstance(value, list):
        return [_durable(item) for item in value]
    return value


def _counts(thread):
    turns = thread['turns']
    return {'turns': len(turns), 'items': sum(len(turn['items']) for turn in turns)}


def _revision(thread):
    """Digest of the whole native history; only regenerated ids, view markers and times stay out."""
    turns = [[_durable({key: value for key, value in turn.items() if key != 'items'}),
              [_durable(item) for item in turn['items']]] for turn in thread['turns']]
    return hashlib.sha256(json.dumps([thread['id'], turns], ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode()).hexdigest()


def _changed(thread, checkpoint):
    """A sanitized reason code for a thread whose revision is no longer its checkpoint's."""
    for key, value in _counts(thread).items():
        if isinstance(checkpoint.get(key), int) and checkpoint[key] != value:
            return f'thread_history_changed_{key}'
    return 'thread_history_changed_content'


def _split(argument):
    """'--model=x' -> ('--model', 'x'); '-c' -> ('-c', None); '-mfoo' -> ('-m', 'foo')."""
    if argument.startswith('--'):
        name, separator, inline = argument.partition('=')
        return name, inline if separator else None
    if argument.startswith('-') and len(argument) > 2:
        return argument[:2], argument[3:] if argument[2] == '=' else argument[2:]
    return argument, None


def _unpersisted(override):
    key, _, value = override.partition('=')
    return key.strip() == 'history.persistence' and value.strip().strip('\'"').lower() == 'save-none'


def _parse(argv):
    if not isinstance(argv, list) or not argv or not all(isinstance(part, str) and part for part in argv):
        raise ValueError('argv must be a non-empty list of non-empty strings')
    executable = argv[0]
    if not {os.path.basename(executable), os.path.basename(os.path.realpath(executable))} & EXECUTABLES:
        raise ValueError('argv[0] must be the codex executable')
    server, thread, index = [], {}, 1
    while index < len(argv):
        name, inline = _split(argv[index])
        index += 1
        if name in THREAD_OPTIONS or name in SERVER_OPTIONS:
            if inline is None:
                if index == len(argv):
                    raise ValueError(f'codex argument {name} needs a value')
                inline, index = argv[index], index + 1
        if name in THREAD_OPTIONS:
            key = THREAD_OPTIONS[name]
            allowed = THREAD_VALUES.get(key)
            if (allowed is not None and inline not in allowed) or (allowed is None and not inline.strip()):
                raise ValueError(f'unsupported codex {name} value: {inline}')
            thread[key] = inline
        elif name in ('-c', '--config'):
            if _unpersisted(inline):
                raise ValueError('Codex history persistence is required')
            server += [name, inline]
        elif name in ('--enable', '--disable'):
            server += [name, _text(inline, name)]
        elif name == '--strict-config':
            if inline is not None:
                raise ValueError('unsupported codex argument: --strict-config=')
            server.append(name)
        else:
            raise ValueError(f'unsupported codex argument: {name}')
    return executable, server, thread


def validate(argv: list[str]) -> None:
    """Raise ValueError unless argv is a Codex launch line this driver can serve."""
    _parse(argv)


def _resolve(executable, search):
    if not os.path.dirname(executable):
        executable = next((os.path.join(part, executable) for part in (search or '').split(os.pathsep)
                           if part and os.access(os.path.join(part, executable), os.X_OK)), None)
        if executable is None:
            raise ValueError('codex executable is not on the private PATH')
    if not os.path.isfile(executable) or not os.access(executable, os.X_OK):
        raise ValueError('codex executable is not runnable')
    return os.path.abspath(executable)


def _start_time(pid):
    """Birth time of a process from /proc, or None where it cannot be read."""
    try:
        with open(f'/proc/{pid}/stat') as stream:
            return stream.read().rsplit(')', 1)[1].split()[19]
    except (OSError, ValueError, IndexError):
        return None


def _mine(pid, spawned):
    """True while pid is the child this process spawned at that birth time, leading its own group."""
    if spawned is None or spawned[0] != pid or spawned[1] is None:
        return False
    try:
        with open(f'/proc/{pid}/stat') as stream:
            stat = stream.read().rsplit(')', 1)[1].split()
        return stat[19] == spawned[1] and int(stat[1]) == os.getpid() and int(stat[2]) == pid
    except (OSError, ValueError, IndexError):
        return False


class _Unreadable(Exception):
    """thread/read cannot return the thread history."""


class _Call:
    __slots__ = ('event', 'result', 'error')

    def __init__(self) -> None:
        self.event, self.result, self.error = threading.Event(), None, None


class _Task:
    __slots__ = ('delivery_id', 'thread_id', 'turn_id', 'done', 'cancelled', 'interaction', 'interrupted')

    def __init__(self, delivery_id, thread_id) -> None:
        self.delivery_id, self.thread_id, self.turn_id = delivery_id, thread_id, None
        self.done, self.cancelled, self.interaction = threading.Event(), threading.Event(), None
        self.interrupted = False


class Driver:
    """One app-server child owned by this worker and its single Codex thread."""

    def __init__(self, options: dict) -> None:
        if not isinstance(options, dict) or set(options) != OPTION_KEYS:
            raise ValueError('options must contain exactly ' + ', '.join(sorted(OPTION_KEYS)))
        if options['provider'] != 'codex':
            raise ValueError('Codex driver requires provider "codex"')
        self._actor = _text(options['actor'], 'actor')
        self._cwd = _directory(options['cwd'], 'cwd')
        self._home = _directory(options['home'], 'home')
        if not isinstance(options['state_dir'], str) or not os.path.isabs(options['state_dir']):
            raise ValueError('state_dir must be an absolute path')
        env = options['env']
        if not isinstance(env, dict) or not all(
                isinstance(key, str) and key and '=' not in key and isinstance(value, str) and '\0' not in key + value
                for key, value in env.items()):
            raise ValueError('env must map non-empty names to strings')
        for key in ('HOME', 'CODEX_HOME'):
            if key in env and os.path.realpath(env[key]) != self._home:
                raise ValueError(f'env {key} must be the private home')
        executable, self._server, self._thread_options = _parse(options['argv'])
        self._env = dict(env, HOME=self._home, CODEX_HOME=self._home)
        self._executable = _resolve(executable, self._env.get('PATH'))
        self._cond = threading.Condition()
        self._pipe, self._close_lock = threading.Lock(), threading.Lock()
        self._proc = self._reader = self._drainer = None
        self._pending, self._next_id, self._broken = {}, 0, None
        self._opened = self._closing = False
        self._thread_id = self._thread = self._revision = None
        self._live, self._inflight, self._messages, self._finished = set(), {}, {}, {}
        self._task, self._returncode = None, None
        self._born, self._used, self._unreadable = None, False, False
        self._spawned = None

    @property
    def returncode(self):
        """Exit status of the app-server child once close() verified its exit."""
        return self._returncode

    def open(self, checkpoint: dict | None) -> None:
        session_id = revision = None
        if checkpoint is not None:
            session_id, revision = _checkpoint(checkpoint)
        with self._cond:
            if self._opened:
                raise DriverError('driver_already_opened')
            self._opened = True
        try:
            proc = subprocess.Popen(
                [self._executable, 'app-server', *self._server, '--listen', 'stdio://'],
                cwd=self._cwd, env=self._env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, start_new_session=True, close_fds=True)
        except OSError as exc:
            raise DriverError('app_server_start_failed') from None
        with self._cond:
            self._proc = proc
        self._spawned = (proc.pid, _start_time(proc.pid))
        self._reader = threading.Thread(target=self._read, args=(proc,), name='codex-app-server', daemon=True)
        self._drainer = threading.Thread(target=self._drain, args=(proc.stderr,), daemon=True)
        self._reader.start()
        self._drainer.start()
        try:
            self._handshake()
            born = None
            if session_id is None:
                born = _field(self._rpc('thread/start', dict(self._thread_options, cwd=self._cwd, ephemeral=False)),
                              'thread')
                if (not isinstance(born, dict) or not isinstance(born.get('id'), str) or not born['id']
                        or born.get('ephemeral') is not False):
                    raise ProtocolError('thread_not_persisted')
                session_id = self._identity(born, born['id'], 'thread_start')['id']
            with self._cond:
                self._thread_id, self._born = session_id, born
            if revision is not None:
                try:
                    resumed = _field(self._rpc('thread/resume', {'threadId': session_id, 'excludeTurns': True}), 'thread')
                except RpcError as exc:
                    raise SessionMismatch(f'thread_resume_refused_{abs(exc.code)}') from None
                if not isinstance(resumed, dict) or resumed.get('id') != session_id:
                    raise SessionMismatch('thread_resume_other_thread')
            current = self._observe()[1]
            if revision is not None and current != revision:
                raise SessionMismatch(_changed(self._thread, checkpoint)) from None
        except BaseException:
            try:
                self._shutdown()
            except DriverError:
                self.destroy()  # a failed start must not leave its child behind
            raise

    def probe(self) -> dict:
        """Native state of the exact thread; ingress_ready admits a task on a verified idle thread."""
        status, revision = self._observe()
        with self._cond:
            self._require_open()
            if self._task is not None:
                reason = 'task_running'
            elif status['type'] == 'active':
                reason = next((name for flag, name in ACTIVE_FLAGS.items() if flag in status.get('activeFlags', [])),
                              'turn_active')
            elif self._live or any(self._inflight.values()):
                reason = 'turn_active'
            elif self._unreadable:
                reason = 'thread_unpersisted'
            elif status['type'] == 'notLoaded':
                reason = 'thread_not_loaded'
            elif status['type'] == 'systemError':
                reason = 'thread_system_error'
            else:
                reason = 'idle'
            ingress = self._task is None and not self._live and not any(self._inflight.values())
            return {'session_id': self._thread_id, 'revision': revision, 'idle': reason == 'idle',
                    'ingress_ready': ingress and status['type'] == 'idle', 'reason': reason, 'pid': self._proc.pid}

    def checkpoint(self) -> dict:
        _, revision = self._observe()
        with self._cond:
            self._require_open()
            if self._unreadable:
                raise DriverError('thread_unpersisted_no_checkpoint')
            thread = self._thread
        extra = {key: thread[key] for key in ('path', 'historyMode', 'cliVersion')
                 if thread.get(key) is None or isinstance(thread[key], str)}
        return dict(extra, **_counts(thread), session_id=thread['id'], revision=revision)

    def run(self, body: str, *, delivery_id: str, reply: bool) -> str:
        if not isinstance(body, str):
            raise ValueError('body must be a string')
        _text(delivery_id, 'delivery_id')
        with self._cond:
            self._require_open()
            if self._closing:
                raise DriverError('driver_closing')
            if self._task is not None:
                raise DriverError('task_already_running')
            task = self._task = _Task(delivery_id, self._thread_id)
        try:
            status, _ = self._observe()
            if status['type'] != 'idle':
                raise DriverError('thread_not_idle')
            result = self._rpc('turn/start', {'threadId': task.thread_id,
                                              'input': [{'type': 'text', 'text': body}],
                                              'clientUserMessageId': delivery_id})
            turn = _turn(_field(result, 'turn'), FINAL_STATUSES | {'inProgress'})
            with self._cond:
                task.turn_id = turn['id']
                self._used = True
            if task.cancelled.is_set() or task.interaction is not None:
                self._interrupt(task)
            completed = self._await(task)
            if task.interaction is not None:
                raise InteractionRequired(task.interaction) from None
            if completed['status'] == 'interrupted':
                if task.cancelled.is_set():
                    raise Cancelled('task_cancelled')
                raise TurnFailed('turn_interrupted')
            if completed['status'] == 'failed':
                raise TurnFailed('turn_failed')
            text = self._final_text(task)
            if not text and not reply:
                raise TurnFailed('turn_without_assistant_message')
            return text
        finally:
            with self._cond:
                self._task = None
                self._live.discard(task.turn_id)
                for store in (self._messages, self._finished):
                    store.pop(task.turn_id, None)
                task.done.set()
                self._cond.notify_all()

    def cancel(self) -> None:
        with self._cond:
            task = self._task
            if task is None or task.done.is_set():
                return
            task.cancelled.set()
            pending = task.turn_id is None
            self._cond.notify_all()
        if not pending:
            try:
                self._interrupt(task)
            except DriverError:
                pass  # run() reports the lost transport.

    def destroy(self) -> None:
        """Emergency stop of the app-server this driver started; nothing else is signalled.

        Only a child that is still ours counts: same PID and birth time as at the
        spawn, a direct child of this process, leading its own process group.
        close() never does this; the supervisor calls it when a stop was refused.
        """
        with self._cond:
            proc, self._closing = self._proc, True
            spawned = self._spawned
        if proc is None:
            return
        self._fail('driver_closing')
        if proc.returncode is None:
            if not _mine(proc.pid, spawned):
                raise DriverError('app_server_identity_unverified')
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
        try:
            proc.wait(timeout=JOIN_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise DriverError('app_server_survived_destroy') from None
        for thread in (self._reader, self._drainer):
            thread.join(JOIN_TIMEOUT)
        with self._cond:
            self._proc, self._thread_id, self._returncode = None, None, proc.returncode


    def close(self) -> None:
        """Cooperative stop of an idle driver; an active task is refused, never aborted."""
        with self._close_lock:
            with self._cond:
                proc = self._proc
                if proc is None:
                    return
                if self._task is not None or self._live or any(self._inflight.values()):
                    raise DriverError('close_refused_task_active')
                self._closing = True
            self._shutdown()

    def _require_open(self):
        if self._broken is not None:
            raise DriverError(self._broken)
        if self._thread_id is None:
            raise NotOpen('driver_not_open')

    def _identity(self, thread, thread_id, call):
        """The server must describe this exact thread in this exact cwd with a known status."""
        if not isinstance(thread, dict) or thread.get('id') != thread_id:
            raise ProtocolError(f'{call}_unexpected_thread')
        _status(thread)
        if not isinstance(thread.get('cwd'), str) or os.path.realpath(thread['cwd']) != self._cwd:
            raise SessionMismatch(f'{call}_cwd_mismatch')
        return thread

    def _read_thread(self, thread_id, include_turns):
        """thread/read with a validated identity; _Unreadable carries a sanitized cause code."""
        try:
            thread = self._identity(_field(self._rpc('thread/read', {'threadId': thread_id,
                                                                   'includeTurns': include_turns}), 'thread'),
                                    thread_id, 'thread_read')
        except RpcError as exc:
            raise _Unreadable(f'thread_read_refused_{abs(exc.code)}') from None
        turns = thread.get('turns') if include_turns else thread.get('turns', [])
        if not isinstance(turns, list):
            raise _Unreadable('thread_history_turns_missing')
        for turn in turns if include_turns else ():
            _turn(turn, FINAL_STATUSES | {'inProgress'})
            if turn.get('itemsView', 'full') != 'full' or not isinstance(turn.get('items'), list):
                raise _Unreadable('thread_history_items_partial')
            for item in turn['items']:
                if not isinstance(item, dict) or not isinstance(item.get('type'), str):
                    raise ProtocolError('thread_item_invalid')
        return thread

    def _observe(self):
        """Confirm the exact thread and refresh its history; returns (status, revision).

        A thread nothing was persisted for yet cannot be read with its history.
        Before its first turn its identity is the thread/start reply or a
        metadata-only read and its history is empty. Such a thread is never
        reported idle, so only a thread whose full history was read can be
        hibernated; a resumed thread must always be readable.
        """
        with self._cond:
            self._require_open()
            thread_id, born, used = self._thread_id, self._born, self._used
        try:
            thread, readable = self._read_thread(thread_id, True), True
        except _Unreadable as refused:
            if born is None:
                raise ProtocolError(str(refused)) from None
            try:
                thread = self._read_thread(thread_id, False)
            except _Unreadable as refused:
                if used:
                    raise ProtocolError(str(refused)) from None
                thread = born
            readable = False
        if not readable and thread.get('turns'):
            raise ProtocolError('thread_history_unexpected_turns')
        with self._cond:
            self._require_open()
            self._unreadable = not readable
            if readable:
                self._thread, self._revision = thread, _revision(thread)
            elif not used:
                self._revision = _revision(dict(thread, turns=[]))  # empty by construction
            return thread['status'], self._revision or ''


    def _handshake(self):
        result = self._rpc('initialize', {'clientInfo': dict(CLIENT, title=f'CCB mailbox worker {self._actor}')},
                           timeout=HANDSHAKE_TIMEOUT)
        home = _field(result, 'codexHome')
        if not isinstance(home, str) or os.path.realpath(home) != self._home:
            raise ProtocolError('codex_home_mismatch')
        self._send({'method': 'initialized', 'params': {}})

    def _final_text(self, task):
        """Last declared answer of the turn, else its last assistant message."""
        with self._cond:
            messages = list(self._messages.get(task.turn_id, ()))
            messages += [(item.get('phase'), item.get('text')) for item in self._finished.get(task.turn_id, {}).get('items', [])
                         if isinstance(item, dict) and item.get('type') == 'agentMessage' and isinstance(item.get('text'), str)]
        answers = [text for phase, text in messages if isinstance(text, str)]
        return ([text for phase, text in messages if phase == 'final_answer'] or answers or [''])[-1]

    def _await(self, task):
        deadline = None
        while True:
            with self._cond:
                self._require_open()
                turn = self._finished.get(task.turn_id)
                if turn is not None:
                    return turn
                stop = False
                if task.interaction is not None or task.cancelled.is_set():
                    now = time.monotonic()
                    if deadline is None:
                        deadline, stop = now + STOP_TIMEOUT, True
                    elif now > deadline:
                        raise DriverError('turn_survived_interrupt')
                if not stop:
                    self._cond.wait(1.0)
            if stop:
                self._interrupt(task)

    def _interrupt(self, task):
        with self._cond:
            if task.turn_id in self._finished or task.interrupted:
                return
            task.interrupted = True
        try:
            self._rpc('turn/interrupt', {'threadId': task.thread_id, 'turnId': task.turn_id})
        except RpcError:
            with self._cond:
                if task.turn_id not in self._finished:
                    raise

    def _rpc(self, method, params, timeout=None):
        call = _Call()
        with self._cond:
            if self._broken is not None:
                raise DriverError(self._broken)
            self._next_id += 1
            self._pending[self._next_id] = call
            request_id = self._next_id
        self._send({'id': request_id, 'method': method, 'params': params})
        if not call.event.wait(RPC_TIMEOUT if timeout is None else timeout):
            self._fail(method.replace('/', '_') + '_timed_out')
        if call.error is not None:
            raise call.error
        return call.result

    def _send(self, message):
        with self._cond:
            stream = None if self._proc is None else self._proc.stdin
        if stream is None:
            self._fail('driver_closed')
            return
        with self._pipe:
            try:
                stream.write(json.dumps(message, separators=(',', ':')).encode() + b'\n')
                stream.flush()
            except (OSError, ValueError):
                self._fail('app_server_stdin_closed')

    def _fail(self, reason):
        with self._cond:
            self._broken = self._broken or reason
            for call in self._pending.values():
                call.error = DriverError(self._broken)
                call.event.set()
            self._pending.clear()
            self._cond.notify_all()

    def _read(self, proc):
        reason = 'app_server_exited'
        try:
            for line in proc.stdout:
                self._frame(line)
        except DriverError as exc:
            reason = str(exc)
        except (OSError, ValueError, TypeError, IndexError, KeyError) as exc:
            reason = 'app_server_transport_failed'
        finally:
            self._fail(reason)

    def _frame(self, line):
        if not line.strip():
            return
        try:
            frame = json.loads(line)
        except ValueError:
            raise ProtocolError('app_server_frame_malformed') from None
        if not isinstance(frame, dict):
            raise ProtocolError('app_server_frame_malformed')
        if 'method' in frame:
            if 'id' in frame:
                self._serve(frame)
            else:
                self._notify(frame)
        elif 'id' in frame:
            self._respond(frame)
        else:
            raise ProtocolError('app_server_frame_malformed')

    def _respond(self, frame):
        request_id = frame['id']
        with self._cond:
            call = self._pending.pop(request_id, None) if isinstance(request_id, int) and not isinstance(request_id, bool) else None
        if call is None:
            return
        error = frame.get('error')
        if isinstance(error, dict) and isinstance(error.get('code'), int) and isinstance(error.get('message'), str):
            call.error = RpcError(error['code'], error['message'])
        elif error is None and 'result' in frame:
            call.result = frame['result']
        else:
            call.error = ProtocolError('malformed codex app-server response')
        call.event.set()

    def _notify(self, frame):
        method, params = frame['method'], frame.get('params')
        if method not in ('thread/status/changed', 'turn/started', 'turn/completed', 'item/started', 'item/completed'):
            return
        if not isinstance(params, dict) or not isinstance(params.get('threadId'), str):
            raise ProtocolError('app_server_notification_malformed')
        with self._cond:
            if params['threadId'] != self._thread_id:
                return
            turn_id = params.get('turnId')
            if method == 'thread/status/changed':
                _status(params)
            elif method == 'turn/started':
                self._live.add(_turn(_field(params, 'turn'), ('inProgress',))['id'])
            elif method == 'turn/completed':
                turn_id = _turn(_field(params, 'turn'), FINAL_STATUSES)['id']
                self._live.discard(turn_id)
                self._inflight.pop(turn_id, None)
                self._finished[turn_id] = params['turn']
                while len(self._finished) > KEPT_TURNS:
                    del self._finished[next(iter(self._finished))]
            elif not isinstance(turn_id, str):
                raise ProtocolError('app_server_notification_malformed')
            elif method == 'item/started':
                self._inflight[turn_id] = self._inflight.get(turn_id, 0) + 1
            else:
                self._inflight[turn_id] = max(0, self._inflight.get(turn_id, 0) - 1)
                item = _field(params, 'item')
                if isinstance(item, dict) and item.get('type') == 'agentMessage' and isinstance(item.get('text'), str):
                    self._messages.setdefault(turn_id, []).append((item.get('phase'), item['text']))
            self._cond.notify_all()

    def _serve(self, frame):
        method, request_id, params = frame['method'], frame['id'], frame.get('params')
        with self._cond:
            if self._broken is not None:
                return
            task = self._task
            if task is not None and not task.done.is_set() and task.interaction is None:
                turn = params.get('turnId') if isinstance(params, dict) else None
                if task.turn_id is None or turn in (None, task.turn_id):
                    task.interaction = method
            self._cond.notify_all()
        if method in REFUSALS:
            answer = {'id': request_id, 'result': REFUSALS[method]}
        else:
            answer = {'id': request_id, 'error': {
                'code': -32000 if method in UNANSWERED else -32601,
                'message': 'interactive input is unavailable in the Codex mailbox worker'}}
        self._send(answer)

    @staticmethod
    def _drain(stream):
        try:
            while stream.read(65536):
                pass
        except (OSError, ValueError):
            pass

    def _shutdown(self):
        """Close stdin and wait for the EOF exit; a child that stays is reported, never signalled."""
        with self._cond:
            proc, self._closing = self._proc, True
        self._fail('driver_closing')
        if self._pipe.acquire(timeout=0.5):  # a writer blocked on a full pipe keeps the lock
            try:
                proc.stdin.close()
            except (OSError, ValueError):
                pass
            finally:
                self._pipe.release()
        try:
            proc.wait(timeout=EXIT_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise DriverError('app_server_did_not_exit') from None
        for thread in (self._reader, self._drainer):
            thread.join(JOIN_TIMEOUT)
        with self._cond:
            self._proc, self._thread_id, self._returncode = None, None, proc.returncode


__all__ = ['Driver', 'DriverError', 'NotOpen', 'ProtocolError', 'SessionMismatch', 'RpcError', 'TurnFailed',
           'Cancelled', 'InteractionRequired', 'validate']
