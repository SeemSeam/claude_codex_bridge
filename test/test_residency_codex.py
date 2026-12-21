"""Codex residency driver: deterministic wire and negative cases against a protocol fake.

The real CLI is exercised by the shared Models loopback fixture (Responses API
streaming), not here.
"""
import contextlib
import json
import os
import signal
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

import pytest

from provider_backends.residency import codex

pytestmark = pytest.mark.skipif(sys.platform != 'linux', reason='Linux tmux mailbox workers only')

STOP_BOUND = 10  # seconds; a refused request must never wait for a human

# A `codex app-server --listen stdio://` stand-in. Scenario names select behaviour;
# threads persist in $FAKE_CODEX_STATE so a new process can resume them.
FAKE = r'''
import json, os, sys, time

SCENARIO, STATE = os.environ['FAKE_CODEX_SCENARIO'], os.environ['FAKE_CODEX_STATE']
DB, JOURNAL = os.path.join(STATE, 'threads.json'), os.path.join(STATE, 'journal.jsonl')
STATUS = {'type': 'idle', 'activeFlags': []}
TURNS = {}
LIVE = {'thread': None, 'active': None}


def out(frame):
    sys.stdout.buffer.write(json.dumps(frame).encode() + b'\n')
    sys.stdout.flush()


def log(event, **fields):
    with open(JOURNAL, 'a') as stream:
        stream.write(json.dumps(dict(event=event, **fields)) + '\n')


def reply(request_id, result=None, error=None):
    out({'id': request_id, 'error': error} if error is not None else {'id': request_id, 'result': result})


def note(method, params):
    out({'method': method, 'params': params})


def marked(turn):
    now = time.time_ns() // 1000000  # lifecycle markers differ on every read
    return dict(turn, startedAt=now, completedAt=now + 1, durationMs=now % 997,
                items=[dict(item, startedAtMs=now, completedAtMs=now + 1) for item in turn['items']])


def record():
    return {'id': LIVE['thread'], 'sessionId': 'tree', 'cliVersion': '0.175.0', 'createdAt': 1,
            'updatedAt': time.time_ns(), 'cwd': os.environ['FAKE_CODEX_CWD'], 'ephemeral': False,
            'modelProvider': 'fake', 'projectId': None, 'preview': '', 'source': 'appServer', 'path': None,
            'historyMode': 'legacy', 'status': STATUS,
            'turns': [marked(turn) for turn in TURNS.get(LIVE['thread'], [])]}


def started(thread):
    return {'thread': thread, 'model': 'fake', 'modelProvider': 'fake', 'cwd': thread['cwd'],
            'approvalPolicy': None, 'sandbox': None, 'approvalsReviewer': None}


def finish(status, texts):
    thread, turn_id = LIVE['thread'], LIVE['active']
    items = [{'id': '%s-item-%d' % (turn_id, n), 'type': 'agentMessage', 'text': text, 'phase': phase}
             for n, (phase, text) in enumerate(texts)]
    if SCENARIO == 'toolkeys':  # a tool item with many long keys: none of it may reach a checkpoint
        items.append({'id': turn_id + '-tool', 'type': 'commandExecution', 'command': 'x' * 4000,
                      'output': {'k' * 200 + str(n): 'v' * 200 for n in range(200)}})
    for item in items:
        note('item/completed', {'threadId': thread, 'turnId': turn_id, 'item': item, 'completedAtMs': 1})
    turn = {'id': turn_id, 'status': status, 'items': items, 'itemsView': 'full',
            'error': None if status != 'failed' else {'message': 'model unavailable'}}
    note('turn/completed', {'threadId': thread, 'turn': marked(turn)})
    STATUS.update(type='idle', activeFlags=[])
    note('thread/status/changed', {'threadId': thread, 'status': STATUS})
    TURNS[thread].append(turn)
    with open(DB, 'w') as stream:
        json.dump(TURNS, stream)
    LIVE['active'] = None


def main():
    if SCENARIO == 'stderr':
        sys.stderr.write('x' * 300000)
        sys.stderr.flush()
    with open(os.path.join(STATE, 'server.json'), 'w') as stream:
        json.dump({'pid': os.getpid(), 'argv': sys.argv[1:], 'home': os.environ.get('HOME'),
                   'codex_home': os.environ.get('CODEX_HOME'), 'tty': os.isatty(0), 'sid': os.getsid(0)}, stream)
    for raw in sys.stdin.buffer:
        frame = json.loads(raw)
        if 'method' not in frame:  # the worker's answer to a server request
            with open(os.path.join(STATE, 'response.json'), 'w') as stream:
                json.dump(frame, stream)
            log('response', id=frame.get('id'))
            if LIVE['active'] is not None:
                finish('interrupted' if SCENARIO == 'approval' else 'completed',
                       [] if SCENARIO == 'approval' else [('final_answer', 'continued after refusal')])
            continue
        method, params, request_id = frame['method'], frame.get('params') or {}, frame.get('id')
        log('recv', method=method, id=request_id, params=params)
        if method == 'initialize':
            if SCENARIO == 'die':
                reply(request_id, {'codexHome': os.environ['CODEX_HOME']})
                sys.exit(3)
            reply(request_id, {'codexHome': '/elsewhere' if SCENARIO.startswith('wrong_home') else os.environ['CODEX_HOME'],
                               'platformFamily': 'unix', 'platformOs': 'linux', 'userAgent': 'fake'})
            if SCENARIO == 'garbage':
                sys.stdout.buffer.write(b'not json\n')
                sys.stdout.flush()
        elif method == 'thread/start':
            LIVE['thread'], TURNS['thread-1'] = 'thread-1', []
            thread = record()
            if SCENARIO == 'ephemeral':
                thread['ephemeral'] = True
            reply(request_id, started(thread))
        elif method == 'thread/resume':
            with open(DB) as stream:
                TURNS.update(json.load(stream))
            LIVE['thread'] = params['threadId']
            if LIVE['thread'] not in TURNS:
                reply(request_id, error={'code': -32000, 'message': 'thread not found'})
                continue
            if SCENARIO == 'history':
                TURNS[LIVE['thread']].append({'id': 'external', 'status': 'completed', 'items': [], 'itemsView': 'full',
                                               'error': None})
            thread = record()
            if SCENARIO == 'swap':
                thread['id'] = 'other'
            reply(request_id, started(thread))
        elif method == 'thread/read':
            if SCENARIO == 'unreadable':  # nothing was ever persisted for the thread
                reply(request_id, error={'code': -32000, 'message': 'thread not found'})
                continue
            thread = record()
            if SCENARIO == 'no_history' and not thread['turns']:
                del thread['turns']  # includeTurns is unsupported while the thread is empty
            if SCENARIO == 'busy':
                thread['status'] = {'type': 'active', 'activeFlags': ['waitingOnApproval']}
            elif SCENARIO == 'notloaded':
                thread['status'] = {'type': 'notLoaded'}
            elif SCENARIO == 'system_error':
                thread['status'] = {'type': 'systemError'}
            elif SCENARIO == 'weird':
                thread['status'] = {'type': 'paused'}
            reply(request_id, {'thread': thread})
        elif method == 'turn/start':
            if SCENARIO == 'no_ack':
                continue
            turn_id = 'turn-%d' % (len(TURNS[LIVE['thread']]) + 1)
            turn = {'id': turn_id, 'status': 'inProgress', 'items': [], 'itemsView': 'full'}
            reply(request_id, {'turn': turn})
            note('turn/started', {'threadId': LIVE['thread'], 'turn': turn})
            STATUS.update(type='active', activeFlags=[])
            note('thread/status/changed', {'threadId': LIVE['thread'], 'status': STATUS})
            LIVE['active'] = turn_id
            log('active', turn=turn_id)
            if SCENARIO == 'approval':
                STATUS['activeFlags'] = ['waitingOnApproval']
                note('thread/status/changed', {'threadId': LIVE['thread'], 'status': STATUS})
                out({'id': 'approval-1', 'method': 'item/commandExecution/requestApproval',
                     'params': {'threadId': LIVE['thread'], 'turnId': turn_id, 'itemId': 'item-9', 'startedAtMs': 1,
                                'command': 'rm'}})
            elif SCENARIO in ('unknown_request', 'user_input'):
                out({'id': 'request-1', 'method': 'item/unknown/request' if SCENARIO == 'unknown_request'
                     else 'item/tool/requestUserInput', 'params': {'threadId': LIVE['thread'], 'turnId': turn_id}})
            elif SCENARIO == 'mute':
                finish('completed', [])
            elif SCENARIO != 'hang':
                finish('completed', [('commentary', 'working'), ('final_answer', 'native answer')])
        elif method == 'turn/interrupt':
            reply(request_id, {})
            log('interrupt', turn=params['turnId'])
            if LIVE['active'] is not None:
                finish('interrupted', [])
    if SCENARIO == 'ignore_eof':
        time.sleep(1.2)  # non-cooperative: leaves only well after stdin closed
    elif SCENARIO in ('ignore_eof_forever', 'wrong_home_ignore_eof'):
        while True:
            time.sleep(1)


main()
'''


def alive(pid):
    try:
        with open(f'/proc/{pid}/stat') as stream:
            return stream.read().rsplit(')', 1)[1].split()[0] not in ('Z', 'X')
    except OSError:
        return False


def wait_until(predicate, timeout=15):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError('fake app-server did not reach the expected state')
        time.sleep(0.02)


def outcome(call, *args, **kwargs):
    """Run call on a thread; returns ([result or exception], thread)."""
    box = []

    def target():
        try:
            box.append(call(*args, **kwargs))
        except Exception as exc:  # the caller asserts on the failure
            box.append(exc)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return box, thread


@pytest.fixture(scope='module')
def fake(tmp_path_factory):
    path = tmp_path_factory.mktemp('codex-fake') / 'app_server.py'
    path.write_text(FAKE)
    return path


@pytest.fixture
def harness(tmp_path, fake):
    launcher = tmp_path / 'codex'  # the executable name is part of the contract
    launcher.write_text('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, fake))
    launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR)
    paths = SimpleNamespace(home=tmp_path / 'home', cwd=tmp_path / 'cwd', state=tmp_path / 'state',
                            other=tmp_path / 'other', launcher=launcher)
    for path in (paths.home, paths.cwd, paths.state, paths.other):
        path.mkdir()

    def options(scenario='normal', argv=None, **overrides):
        base = dict(provider='codex', actor='alpha', cwd=str(paths.cwd), home=str(paths.home),
                    state_dir=str(paths.state), argv=argv if argv is not None else [
                        str(launcher), '-c', 'disable_paste_burst=true', '--enable', 'feat', '--strict-config',
                        '--model', 'gpt-x', '--sandbox', 'read-only', '--ask-for-approval', 'on-request'],
                    env=dict(PATH=os.environ.get('PATH', os.defpath), FAKE_CODEX_SCENARIO=scenario,
                             FAKE_CODEX_STATE=str(paths.state), FAKE_CODEX_CWD=str(paths.cwd)))
        return dict(base, **overrides)

    return SimpleNamespace(options=options, **vars(paths))


def events(harness):
    path = harness.state / 'journal.jsonl'
    text = path.read_text() if path.exists() else ''
    return [json.loads(line) for line in text.split('\n')[:-1]]  # the last line may still be writing


def received(harness, method):
    return [event['params'] for event in events(harness) if event['event'] == 'recv' and event['method'] == method]


def methods(harness):
    return [event['method'] for event in events(harness) if event['event'] == 'recv']


def interrupts(harness):
    return [event['turn'] for event in events(harness) if event['event'] == 'interrupt']


@contextlib.contextmanager
def opened(harness, scenario='normal', checkpoint=None, **overrides):
    driver = codex.Driver(harness.options(scenario, **overrides))
    driver.open(checkpoint)
    try:
        yield driver
    finally:
        driver.close()


def test_validate_keeps_supported_startup_arguments():
    assert codex.validate(['codex']) is None
    executable, server, thread = codex._parse([
        'codex', '-c', 'disable_paste_burst=true', '--enable=feat', '--strict-config',
        '--model', 'gpt-x', '-s', 'read-only', '--ask-for-approval=never'])
    assert executable == 'codex'
    assert server == ['-c', 'disable_paste_burst=true', '--enable', 'feat', '--strict-config']
    assert thread == {'model': 'gpt-x', 'sandbox': 'read-only', 'approvalPolicy': 'never'}


@pytest.mark.parametrize('argv', [
    [], 'codex', ['claude'], ['/bin/sh'], ['codex', 1], ['codex', 'prompt'], ['codex', '--'],
    ['codex', 'resume'], ['codex', 'resume', 'id'], ['codex', 'fork', 'id'], ['codex', '--last'],
    ['codex', '--remote', 'unix://x'], ['codex', 'app-server'], ['codex', '--listen', 'ws://x'], ['codex', 'exec', 'p'],
    ['codex', '-C', '/'], ['codex', '-p', 'x'], ['codex', '--full-auto'], ['codex', '--model'],
    ['codex', '--dangerously-bypass-approvals-and-sandbox'], ['codex', '--dangerously-bypass-hook-trust'],
    ['codex', '-s', 'unlimited'], ['codex', '-a', 'yolo'], ['codex', '-c'],
    ['codex', '-c', 'history.persistence="save-none"'], ['codex', '-c', 'history.persistence = save-none']])
def test_validate_rejects_incompatible_launch_lines(argv):
    with pytest.raises(ValueError):
        codex.validate(argv)


@pytest.mark.parametrize('change', [
    lambda options: options.pop('actor'), lambda options: options.update(provider='claude'),
    lambda options: options.update(extra=1), lambda options: options.update(cwd='relative'),
    lambda options: options.update(cwd='/nonexistent-dir'), lambda options: options.update(home='/nonexistent-dir'),
    lambda options: options.update(state_dir='relative'), lambda options: options.update(env={'PATH': 1}),
    lambda options: options.update(env={'': 'x'}), lambda options: options['env'].update(CODEX_HOME='/'),
    lambda options: options['env'].update(HOME='/'),
    lambda options: (options['env'].update(PATH='/nonexistent'), options.update(argv=['codex'])),
    lambda options: options.update(argv=['codex', 'resume'])])
def test_driver_rejects_invalid_options(harness, change):
    options = harness.options()
    change(options)
    with pytest.raises(ValueError):
        codex.Driver(options)


@pytest.mark.parametrize('scenario', ['normal', 'stderr'])
def test_fresh_open_owns_an_isolated_stdio_app_server(harness, scenario):
    with opened(harness, scenario) as driver:
        probe = driver.probe()
        assert probe == dict(session_id='thread-1', revision=probe['revision'], idle=True, ingress_ready=True,
                             reason='idle', pid=probe['pid'])
        assert len(probe['revision']) == 64
        server = json.loads((harness.state / 'server.json').read_text())
        assert probe['pid'] == server['pid'] != os.getpid()
        assert server['argv'] == ['app-server', '-c', 'disable_paste_burst=true', '--enable', 'feat', '--strict-config',
                                  '--listen', 'stdio://']
        assert server['home'] == server['codex_home'] == str(harness.home.resolve())
        assert server['tty'] is False and server['sid'] == server['pid']
        assert methods(harness)[:4] == ['initialize', 'initialized', 'thread/start', 'thread/read']
        assert received(harness, 'thread/start') == [dict(cwd=str(harness.cwd.resolve()), ephemeral=False, model='gpt-x',
                                                          sandbox='read-only', approvalPolicy='on-request')]
        assert driver.checkpoint() == dict(session_id='thread-1', revision=probe['revision'], path=None,
                                           historyMode='legacy', cliVersion='0.175.0', turns=0, items=0)
    assert driver.returncode == 0 and not alive(server['pid'])
    with pytest.raises(codex.DriverError):
        driver.probe()
    driver.close()


def test_run_returns_the_final_answer_after_confirmed_completion(harness):
    with opened(harness) as driver:
        before = driver.probe()
        assert driver.run('ordinary task', delivery_id='delivery-1', reply=False) == 'native answer'
        assert driver.run('caller reply delivery', delivery_id='delivery-2', reply=True) == 'native answer'
        after = driver.probe()
        assert after['idle'] and after['reason'] == 'idle' and after['session_id'] == before['session_id']
        assert after['revision'] != before['revision']
    assert received(harness, 'turn/start') == [
        dict(threadId='thread-1', input=[dict(type='text', text='ordinary task')], clientUserMessageId='delivery-1'),
        dict(threadId='thread-1', input=[dict(type='text', text='caller reply delivery')], clientUserMessageId='delivery-2')]


def test_reply_delivery_returns_empty_only_once_the_turn_completed(harness):
    with opened(harness, 'mute') as driver:
        assert driver.run('caller reply', delivery_id='delivery-1', reply=True) == ''
        with pytest.raises(codex.TurnFailed, match='turn_without_assistant_message'):
            driver.run('ordinary task', delivery_id='delivery-2', reply=False)
        assert driver.probe()['idle']


def test_revision_ignores_lifecycle_markers_and_tracks_history(harness):
    with opened(harness) as driver:
        first = driver.probe()['revision']
        assert driver.probe()['revision'] == first
        driver.run('one', delivery_id='delivery-1', reply=False)
        second = driver.probe()['revision']
        assert second != first and driver.probe()['revision'] == second


def test_checkpoint_stays_bounded_whatever_the_history_holds(harness):
    with opened(harness, 'toolkeys') as driver:
        assert driver.run('use a tool', delivery_id='delivery-1', reply=False) == 'native answer'
        checkpoint = driver.checkpoint()
        encoded = json.dumps(checkpoint)
        assert checkpoint['turns'] == 1 and checkpoint['items'] == 3
        assert len(encoded) < 512 and 'kkkk' not in encoded


def test_checkpoint_reopens_the_exact_thread_without_fallback(harness):
    with opened(harness) as driver:
        driver.run('one', delivery_id='delivery-1', reply=False)
        checkpoint = driver.checkpoint()
    with opened(harness, checkpoint=checkpoint) as driver:
        probe = driver.probe()
        assert probe['idle'] and probe['session_id'] == checkpoint['session_id']
        assert probe['revision'] == checkpoint['revision']
        assert driver.run('two', delivery_id='delivery-2', reply=False) == 'native answer'
    assert methods(harness).count('thread/start') == 1
    assert received(harness, 'thread/resume') == [dict(threadId='thread-1', excludeTurns=True)]


@pytest.mark.parametrize('scenario, checkpoint, error, match', [
    ('swap', 'valid', codex.SessionMismatch, 'thread_resume_other_thread'),
    ('history', 'valid', codex.SessionMismatch, 'thread_history_changed'),
    ('unreadable', 'valid', codex.ProtocolError, 'thread_read_refused'),
    ('normal', dict(session_id='missing', revision='0' * 64), codex.SessionMismatch, 'thread_resume_refused'),
    ('normal', dict(session_id='thread-1'), ValueError, 'revision'),
    ('normal', dict(session_id='', revision='0' * 64), ValueError, 'session_id')])
def test_resume_never_falls_back_to_a_fresh_thread(harness, scenario, checkpoint, error, match):
    with opened(harness) as driver:
        driver.run('one', delivery_id='delivery-1', reply=False)
        valid = driver.checkpoint()
    driver = codex.Driver(harness.options(scenario))
    with pytest.raises(error, match=match):
        driver.open(valid if checkpoint == 'valid' else checkpoint)
    assert methods(harness).count('thread/start') == 1
    assert (driver.returncode is None) is (error is ValueError)
    driver.close()


@pytest.mark.parametrize('scenario', ['no_history', 'unreadable'])
def test_fresh_thread_without_readable_history_keeps_its_id_but_cannot_hibernate(harness, scenario):
    with opened(harness, scenario) as driver:
        probe = driver.probe()
        assert probe['idle'] is False and probe['reason'] == 'thread_unpersisted' and probe['ingress_ready'] is True
        assert probe['session_id'] == 'thread-1' and len(probe['revision']) == 64
        with pytest.raises(codex.DriverError, match='thread_unpersisted_no_checkpoint'):
            driver.checkpoint()
        assert driver.run('first task', delivery_id='delivery-1', reply=False) == 'native answer'
        if scenario == 'no_history':  # the first turn makes the history readable
            assert driver.probe()['idle'] and driver.checkpoint()['session_id'] == 'thread-1'
        else:
            with pytest.raises(codex.ProtocolError, match='thread_read_refused'):
                driver.probe()
    assert methods(harness).count('thread/start') == 1


@pytest.mark.parametrize('scenario, method, answer', [
    ('approval', 'item/commandExecution/requestApproval', {'decision': 'cancel'}),
    ('unknown_request', 'item/unknown/request', {'code': -32601}),
    ('user_input', 'item/tool/requestUserInput', {'code': -32000})])
def test_pending_server_requests_are_refused_and_fail_the_task(harness, scenario, method, answer):
    with opened(harness, scenario) as driver:
        started = time.monotonic()
        with pytest.raises(codex.InteractionRequired) as refused:
            driver.run('needs a human', delivery_id='delivery-1', reply=False)
        assert refused.value.method == method
        assert time.monotonic() - started < STOP_BOUND
        response = json.loads((harness.state / 'response.json').read_text())
        assert answer.items() <= response.get('result', response.get('error')).items()
        probe = driver.probe()
        assert probe['idle'] and probe['reason'] == 'idle'
    assert interrupts(harness) == ['turn-1']


@pytest.mark.parametrize('scenario, reason', [
    ('busy', 'waiting_on_approval'), ('notloaded', 'thread_not_loaded'), ('system_error', 'thread_system_error')])
def test_probe_reports_only_native_idle(harness, scenario, reason):
    with opened(harness, scenario) as driver:
        probe = driver.probe()
        assert probe['idle'] is False and probe['reason'] == reason and probe['ingress_ready'] is False
        with pytest.raises(codex.DriverError, match='thread_not_idle'):
            driver.run('body', delivery_id='delivery-1', reply=False)
    assert 'turn/start' not in methods(harness)


@pytest.mark.parametrize('scenario, error, match', [
    ('weird', codex.ProtocolError, 'thread_status_unknown'), ('ephemeral', codex.ProtocolError, 'thread_not_persisted'),
    ('wrong_home', codex.ProtocolError, 'codex_home_mismatch')])
def test_unknown_or_unpersisted_native_state_is_refused(harness, scenario, error, match):
    driver = codex.Driver(harness.options(scenario))
    with pytest.raises(error, match=match):
        driver.open(None)
    assert driver.returncode is not None and not alive(json.loads((harness.state / 'server.json').read_text())['pid'])


def test_ingress_ready_admits_only_a_verified_idle_thread(harness):
    with opened(harness, 'no_history') as driver:
        probe = driver.probe()  # fresh thread whose history nothing was persisted for yet
        assert probe['ingress_ready'] is True and probe['session_id'] == 'thread-1' and probe['idle'] is False
        assert driver.run('fresh task', delivery_id='delivery-1', reply=False) == 'native answer'
    with opened(harness) as driver:
        driver.run('one', delivery_id='delivery-1', reply=False)
        checkpoint = driver.checkpoint()
    driver = codex.Driver(harness.options('unreadable'))
    with pytest.raises(codex.ProtocolError, match='thread_read_refused'):
        driver.open(checkpoint)
    with pytest.raises(codex.DriverError):
        driver.probe()  # a resumed thread that cannot be read is never admitted


def test_thread_outside_the_worker_cwd_is_refused(harness):
    options = harness.options()
    options['env']['FAKE_CODEX_CWD'] = str(harness.other)
    driver = codex.Driver(options)
    with pytest.raises(codex.SessionMismatch, match='cwd'):
        driver.open(None)
    assert driver.returncode is not None


def test_cancel_interrupts_only_the_exact_running_turn(harness):
    with opened(harness, 'hang') as driver:
        box, thread = outcome(driver.run, 'slow', delivery_id='delivery-1', reply=False)
        wait_until(lambda: any(event['event'] == 'active' for event in events(harness)))
        busy = driver.probe()
        assert busy['idle'] is False and busy['reason'] == 'task_running' and busy['ingress_ready'] is False
        with pytest.raises(codex.DriverError, match='task_already_running'):
            driver.run('second', delivery_id='delivery-2', reply=False)
        driver.cancel()
        thread.join(15)
        assert not thread.is_alive() and isinstance(box[0], codex.Cancelled)
        driver.cancel()
        assert interrupts(harness) == ['turn-1']
        assert driver.probe()['idle']


def test_close_refuses_an_active_task_without_aborting_it(harness):
    driver = codex.Driver(harness.options('hang'))
    driver.open(None)
    box, thread = outcome(driver.run, 'slow', delivery_id='delivery-1', reply=False)
    wait_until(lambda: any(event['event'] == 'active' for event in events(harness)))
    with pytest.raises(codex.DriverError, match='active'):
        driver.close()
    assert thread.is_alive() and interrupts(harness) == []
    driver.cancel()
    thread.join(15)
    assert isinstance(box[0], codex.Cancelled)
    driver.close()
    assert driver.returncode == 0


def test_child_ignoring_eof_is_reported_and_never_signalled(harness, monkeypatch):
    monkeypatch.setattr(codex, 'EXIT_TIMEOUT', 0.3)
    driver = codex.Driver(harness.options('ignore_eof'))
    driver.open(None)
    pid = driver.probe()['pid']
    with pytest.raises(codex.DriverError, match='did_not_exit'):
        driver.close()
    assert driver.returncode is None and alive(pid)
    wait_until(lambda: not alive(pid))  # the fake leaves on its own; the driver only waited
    driver.close()
    assert driver.returncode == 0


def test_destroy_stops_only_the_identity_verified_child(harness, monkeypatch):
    monkeypatch.setattr(codex, 'EXIT_TIMEOUT', 0.3)
    bystander = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])  # not the driver's
    try:
        driver = codex.Driver(harness.options('ignore_eof_forever'))
        driver.open(None)
        pid = driver.probe()['pid']
        with pytest.raises(codex.DriverError, match='did_not_exit'):
            driver.close()
        assert alive(pid) and driver.returncode is None  # close() never forces
        driver.destroy()
        assert driver.returncode == -signal.SIGKILL and not alive(pid)
        assert bystander.poll() is None
        driver.destroy()  # nothing is left to stop
    finally:
        bystander.kill()
        bystander.wait()


def test_failed_start_cleans_up_a_child_that_ignores_eof(harness, monkeypatch):
    monkeypatch.setattr(codex, 'EXIT_TIMEOUT', 0.3)
    driver = codex.Driver(harness.options('wrong_home_ignore_eof'))
    with pytest.raises(codex.ProtocolError, match='codex_home_mismatch'):
        driver.open(None)
    pid = json.loads((harness.state / 'server.json').read_text())['pid']
    assert driver.returncode == -signal.SIGKILL and not alive(pid)


@pytest.mark.parametrize('scenario, match', [('garbage', 'malformed'), ('die', 'exited')])
def test_broken_transport_fails_closed_without_orphans(harness, scenario, match):
    driver = codex.Driver(harness.options(scenario))
    with pytest.raises(codex.DriverError, match=match):
        driver.open(None)
    assert driver.returncode is not None and not alive(json.loads((harness.state / 'server.json').read_text())['pid'])


def test_unacknowledged_turn_fails_within_the_rpc_timeout(harness, monkeypatch):
    monkeypatch.setattr(codex, 'RPC_TIMEOUT', 0.5)
    with opened(harness, 'no_ack') as driver:
        driver.cancel()
        with pytest.raises(codex.DriverError, match='turn_start_timed_out'):
            driver.run('lost', delivery_id='delivery-1', reply=False)
    assert interrupts(harness) == []


SMOKE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'residency_smoke.py')  # absolute: restarts re-run it


def _pid1_lo_only():
    """This process is the init of an isolated namespace: no nested unshare is needed."""
    if os.getpid() != 1:
        return False
    try:
        with open('/proc/net/dev') as stream:
            names = [line.split(':')[0].strip() for line in stream.read().splitlines()[2:]]
    except OSError:
        return False
    return bool(names) and all(name == 'lo' for name in names)


@pytest.mark.skipif(not os.environ.get('CCB_CODEX_RESIDENCY_REPRO') or not _pid1_lo_only(),
                    reason='opt-in, and only as the init of an isolated lo-only namespace')
def test_codex_real_hibernate_and_resume(tmp_path, monkeypatch):
    """Real resume through the smoke's own launch: a codex worker takes a task, hibernates, is resumed.

    This process must already be the init of the isolated namespace, started like a QA round. The
    autouse provider stubs come first on PATH, so they are dropped for the real codex.
    CCB_CODEX_RESIDENCY_REPRO_CALLER names the caller (default pi); ``--quick`` wakes, sleeps, resumes
    and restarts. argv, environment and cwd are restored afterwards.
    """
    import residency_smoke

    monkeypatch.setenv('PATH', os.environ['PATH'].removeprefix(str(tmp_path / '.stub-bin') + os.pathsep))
    arguments = ['--alpha', os.environ.get('CCB_CODEX_RESIDENCY_REPRO_CALLER', 'pi'), '--beta', 'codex', '--quick']
    root = tempfile.mkdtemp(prefix='c-', dir='/tmp')  # short: the project root and its sockets live under it
    environment, cwd = dict(os.environ), os.getcwd()
    monkeypatch.setattr(residency_smoke, '__file__', SMOKE)  # restart re-executes it from another cwd
    monkeypatch.setattr(sys, 'argv', [SMOKE, *arguments, '--root', root])
    monkeypatch.chdir(root)
    try:
        residency_smoke.main()
    finally:
        os.chdir(cwd)
        os.environ.clear()
        os.environ.update(environment)
        shutil.rmtree(root, ignore_errors=True)