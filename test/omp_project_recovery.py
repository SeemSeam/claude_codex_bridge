"""Restart, reload and the faults of the isolated OMP project, through the real CLI alone.

``restart(p)``: ``restart beta`` on a pane mid-task is refused and touches nothing; on a resting
worker it replaces pane, worker and record and binds the same native session again; ``reload``
(a dry run, then a view-only sidebar change) moves no worker, child, record or history; a normal
``kill`` (``forced=false``, ``unmounted``) ends every process of the project, the same project
starts again with one daemon, its jobs and its session, and is stopped the same way again.

``fault(p)``: ``p.fault`` names one, ``None`` runs all three in one project, in this order:

* ``child``   the native child of an idle resident worker is SIGKILLed. The worker leaves with it
              and the daemon's successor must bring the same session back; no task is lost.
* ``ccbd``    the mounted daemon is SIGKILLed. The keeper's successor must take the sleeping
              workers as they are (their record adopted, none woken), and the next task must
              still restore the same session.
* ``worker``  a hibernated worker is SIGTERMed, the exit a pane hang-up gives it. Its successor
              must be authenticated before anything calls it hibernated, work must reach neither
              the dead worker's record nor a blank session, and the normal stop must still work.
              It runs last: this is the fault known to strand the checkpoint record.

Around every fault the mailbox is left alone. A signal goes only through the pidfd of a process
first proven to be this project's (its PID namespace, kernel birth, parent, command line and
working directory, its pane or its lease). Nothing is forced, rewritten or bypassed: what the
product cannot do is raised as ``RecoveryBlocked``, a check that does not hold as
``RecoveryFailed``; both carry ``report``, and every transition went to ``p.log`` first.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import time
import uuid

ALPHA, BETA = 'alpha', 'beta'
FAULTS = ('child', 'ccbd', 'worker')
DAEMON, KEEPER = 'ccbd/main.py', 'ccbd/keeper_main.py'
PANE_FIELDS = ('#{pane_id}|#{pane_dead}|#{pane_pid}|#{@ccb_agent}|#{@ccb_project_id}'
               '|#{@ccb_session_id}|#{@ccb_managed_by}')
RELOAD_KEYS = ('reload_status', 'dry_run', 'mutation_enabled', 'plan_class', 'future_safe_to_apply')
CLAIMING_NOTHING = (None, 'missing', 'unknown', 'unreachable', 'waking', 'quiescing')
ASK_S = 30          # the ask CLI returns once the daemon accepted the job
SETTLE_S = 60       # a held answer, its completion event, the job and the caller's receipt
REST_S = 150        # the idle window, the probes on both sides of it, a native start
EXIT_S = 10         # how long a signalled process is given to leave
SUCCESSOR_S = 90    # a replaced pane: the daemon's heartbeat, its backoff and a native start
DAEMON_S = 150      # the keeper's restart of a lost daemon, inside its own startup bound
START_S = 150       # the official start: the startup transaction and both panes
RELOAD_S = 75       # the reload RPC allows 30 s; the CLI adds its own start
RESTART_S = 120     # a restart settles the worker, then launches a pane
PROBE_GRACE_S = 8   # beyond one probe interval before a cached residency state is stale


class RecoveryBlocked(RuntimeError):
    """The product has no supported way past this point; ``report`` holds the timeline and the findings."""


class RecoveryFailed(AssertionError):
    """A check on what was observed did not hold; ``report`` holds the timeline and the findings."""


class Trace:
    """The timeline of one scenario: every transition as it was observed, and what did not hold."""

    def __init__(self, p, scenario):
        self.p, self.started = p, time.monotonic()
        self.report = dict(scenario=scenario, fault=getattr(p, 'fault', None), mode=getattr(p, 'mode', None),
                           timing=getattr(p, 'timing', None), events=[], findings=[], jobs=[])

    def log(self, label, **fields):
        self.report['events'].append(dict(t=round(time.monotonic() - self.started, 2), label=label, **fields))
        self.p.log(label, **fields)

    def note(self, code, *, blocked=False, **evidence):
        """Record what is wrong: a check that failed, or something the product cannot do."""
        finding = dict(code=code, blocked=blocked, **evidence)
        self.report['findings'].append(finding)
        self.log('BLOCKED' if blocked else 'FAILED', **finding)

    def fail(self, code, *, blocked=False, **evidence):
        self.note(code, blocked=blocked, **evidence)
        self.stop()

    def stop(self):
        """End the scenario on what was noted; a failed check outranks a blocker."""
        findings = self.report['findings']
        if findings:
            raise _with(RecoveryBlocked if all(item['blocked'] for item in findings) else RecoveryFailed,
                        self.report)


def _with(kind, report):
    problem = kind('; '.join(item['code'] + (' (blocked)' if item['blocked'] else '') for item in report['findings'])
                   or getattr(kind, '__name__', 'failed'))
    problem.report = report
    return problem


# -- the kernel, tmux and the CLI ---------------------------------------------------------------

def _stat(pid):
    """``(parent pid, kernel birth)`` of one live process; ``None`` once it is gone or a zombie."""
    try:
        fields = Path(f'/proc/{int(pid)}/stat').read_text().rsplit(')', 1)[1].split()
    except (OSError, ValueError, IndexError):
        return None
    return None if fields[0] in ('Z', 'X') else int(fields[1]), int(fields[19])


def _argv(pid) -> list[str]:
    try:
        return Path(f'/proc/{int(pid)}/cmdline').read_bytes().decode('utf-8', 'replace').split('\0')
    except OSError:
        return []


def _children(pid) -> list[str]:
    try:
        return Path(f'/proc/{pid}/task/{pid}/children').read_text().split()
    except OSError:
        return []


def _same(pid, birth) -> bool:
    """Whether ``pid`` is still the process born at ``birth``."""
    stat = _stat(pid)
    return stat is not None and stat[1] == birth


def _under(path, root) -> bool:
    real = os.path.realpath(path)
    return real == root or real.startswith(root + os.sep)


def _private() -> bool:
    """This process shares its PID and network namespaces with the isolated run alone.

    PID 1 is the driver, the first process of its own PID namespace, and the only network
    interface is the loopback of a new network namespace: nothing of the host is reachable.
    """
    try:
        init = Path('/proc/1/cmdline').read_bytes()
        links = [line.split(':')[0].strip() for line in Path('/proc/net/dev').read_text().splitlines()[2:]]
    except OSError:
        return False
    return os.getpid() == 1 or b'omp_project_smoke.py' in init and all(link == 'lo' for link in links)


def _prove(p, pid, birth, role, *, parent=None, name=None) -> bool:
    """Whether the kernel and tmux say ``pid`` is the live ``role`` of this project, born at ``birth``.

    Read from them alone. The PID namespace is this one's; the birth is the recorded one and the
    parent the expected one. A daemon carries this project as its ``--project``; a worker is the
    process of its agent's one live pane, working under the project; a native child is the direct
    son of that worker that the project's own observer reports, started on the project's files.
    """
    root, home = os.path.realpath(p.root), os.path.realpath(p.home)
    if type(pid) is not int or pid <= 1 or not _private():
        return False
    stat = _stat(pid)
    if stat is None or stat[1] != birth or (parent is not None and stat[0] != parent):
        return False
    try:
        if os.readlink(f'/proc/{pid}/ns/pid') != os.readlink('/proc/self/ns/pid'):
            return False
        argv, cwd = _argv(pid), os.path.realpath(f'/proc/{pid}/cwd')
    except OSError:
        return False
    if role == 'ccbd':
        return (any(part.endswith('/' + DAEMON) for part in argv)
                and any(part == '--project' and index + 1 < len(argv)
                        and os.path.realpath(argv[index + 1]) == root for index, part in enumerate(argv)))
    if not _under(cwd, root):
        return False
    if role == 'worker':
        panes = [row for row in _panes(p) or [] if row['agent'] == name and not row['dead']]
        return (len(panes) == 1 and panes[0]['pid'] == pid
                and any(part.endswith('/provider_backends/omp/worker.py') for part in argv))
    import omp_project_model
    return (parent is not None and (omp_project_model.observe(p, name) or {}).get('pid') == pid
            and any(_under(part, root) or _under(part, home) for part in argv if part.startswith('/')))


def _arm(p, pid, birth, role, *, parent=None, name=None) -> dict | None:
    """A pidfd on one proven process of this project, or ``None`` when nothing proves it.

    The descriptor is opened only after the proof, and the birth is then read once more through
    the PID: a number reused in between belongs to another process, and then the descriptor is
    closed and nothing is armed.
    """
    if not _prove(p, pid, birth, role, parent=parent, name=name):
        return None
    try:
        fd = os.pidfd_open(pid)
    except OSError:
        return None
    try:
        if not _same(pid, birth) or select.select([fd], [], [], 0)[0]:
            os.close(fd)
            return None
    except BaseException:
        os.close(fd)
        raise
    return dict(pid=pid, birth=birth, role=role, fd=fd)


def _disarm(armed):
    os.close(armed['fd'])


def _fire(armed, sig) -> dict:
    """One signal, through the pidfd of the process proven when it was armed; never to a number alone.

    The birth is read once more first: a process that ended since is left alone, its descriptor
    readable and its number possibly someone else's by now. Once open, the descriptor is that
    process: what is sent through it cannot reach a later occupant of the number.
    """
    pid, fd = armed['pid'], armed['fd']
    try:
        if not _same(pid, armed['birth']) or select.select([fd], [], [], 0)[0]:
            return dict(sent=False, exited=True, signal=sig.name)
        signal.pidfd_send_signal(fd, sig)
        started = time.monotonic()
        gone = bool(select.select([fd], [], [], EXIT_S)[0])
        return dict(sent=True, signal=sig.name, exited=gone, after_s=round(time.monotonic() - started, 3))
    finally:
        os.close(fd)


def _panes(p) -> list[dict] | None:
    """Every pane of the project's private server as tmux describes it; ``None`` without a server."""
    try:
        answer = p.tmux('list-panes', '-a', '-F', PANE_FIELDS)
    except Exception:
        return None
    rows = []
    for line in answer.splitlines():
        pane, dead, pid, agent, project, launch, managed = line.split('|')
        rows.append(dict(pane=pane, dead=dead == '1', pid=int(pid) if pid.isdigit() and int(pid) else None,
                         agent=agent, project=project, launch=launch, managed=managed))
    return rows


def _owned(p, name) -> dict:
    """What tmux and the kernel show of one agent now: its panes, the worker of its live pane, that worker's children."""
    rows = [row for row in _panes(p) or [] if row['agent'] == name]
    live = [row for row in rows if not row['dead'] and row['pid']]
    found = dict(pane=None, panes=len(rows), live=len(live), worker=None, birth=None, children=[],
                 launch=live[0]['launch'] if live else None, project=live[0]['project'] if live else None,
                 managed=live[0]['managed'] if live else None)
    if len(live) != 1:
        return found
    stat = _stat(live[0]['pid'])
    if stat is None:
        return dict(found, pane=live[0]['pane'])
    stats = [(int(child), _stat(int(child))) for child in _children(live[0]['pid'])]
    return dict(found, pane=live[0]['pane'], worker=live[0]['pid'], birth=stat[1],
                children=[dict(pid=pid, birth=birth[1]) for pid, birth in stats if birth])


def _census(p, script) -> list[int]:
    """PIDs of the namespace's live processes running the repository's ``script`` (its daemon or its keeper)."""
    return sorted(item.get('pid') for item in p.processes()
                  if item.get('state') != 'Z' and script in str(item.get('cmd') or ''))


def _project_pids(p) -> list[list[int]]:
    """``(pid, birth)`` of every daemon, keeper, worker and native child of the project right now."""
    found = [[pid, _stat(pid)[1]] for pid in _census(p, DAEMON) + _census(p, KEEPER) if _stat(pid)]
    for name in (ALPHA, BETA):
        owned = _owned(p, name)
        if owned['worker'] and _stat(owned['worker']):
            found.append([owned['worker'], owned['birth']])
        found.extend([child['pid'], child['birth']] for child in owned['children'])
    return found


def _text(result) -> str:
    if isinstance(result, subprocess.CompletedProcess):
        return (result.stdout or '') + (result.stderr or '')
    return '' if result is None else str(result)


def _kv(text) -> dict:
    """The first ``key: value`` line of each key in one CLI answer."""
    found = {}
    for line in text.splitlines():
        key, separator, value = line.partition(': ')
        if separator and key and key not in found:
            found[key] = value.strip()
    return found


def _values(text, key) -> list[str]:
    return [line.partition(': ')[2].strip() for line in text.splitlines() if line.startswith(key + ': ')]


def _first(pattern, text) -> str | None:
    found = re.search(pattern, text)
    return found.group(1) if found else None


def _fields(result) -> tuple[dict, int | None]:
    """``(fields, exit code)`` of one answer: CLI text, or a mapping the driver built, taken as it is."""
    if dataclasses.is_dataclass(result) and not isinstance(result, type):
        result = dataclasses.asdict(result)
    if isinstance(result, dict):
        return {key: 'true' if value is True else 'false' if value is False else value for key, value in result.items()}, None
    return _kv(_text(result)), getattr(result, 'returncode', None)


def _sha(value) -> str | None:
    if value is None:
        return None
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _clip(text, size=700) -> str:
    return str(text)[-size:]


def _json(path: Path):
    """``(record, error)`` of one JSON file: ``(None, None)`` when there is none."""
    try:
        return json.loads(path.read_bytes()), None
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError) as exc:
        return None, type(exc).__name__


def _ps(p) -> dict:
    """The user's own view of the project: ``ccb ps``."""
    result = p.run('ps', timeout=30)
    text = _text(result)
    return dict(rc=result.returncode, ccbd_state=_kv(text).get('ccbd_state'), agents=_values(text, 'agent'))


def _daemon_log(p, lines=12) -> str:
    """The end of what the daemon wrote to stderr, when there is one."""
    return _clip('\n'.join(p.ccbd_log(lines)))


def _keeper_log(p, lines=12) -> str:
    """The end of the keeper's own stderr log, beside the daemon's, when there is one."""
    try:
        return _clip('\n'.join((p.paths.ccbd_dir / 'keeper.stderr.log')
                              .read_text(errors='replace').splitlines()[-lines:]))
    except OSError:
        return ''


# -- what the project says of itself --------------------------------------------------------------

def _row(p, name) -> dict:
    """The memory panel's cached row for one agent; a daemon that cannot answer says so, not a state."""
    try:
        row = p.state(name)
    except Exception as exc:
        return {'state': 'unreachable', 'reason': type(exc).__name__}
    return dict(row) if isinstance(row, dict) else {'state': 'missing'}


def _history(p, name) -> list[list[str]]:
    """The native conversation as ``(role, text)`` in file order, OMP's own reminders removed."""
    import omp_fixture_classifier
    import omp_project_model
    clean, text = omp_fixture_classifier.without_reminders, omp_fixture_classifier.content_text
    return [[message.get('role') or '', clean(text(message.get('content')))] for message in omp_project_model.history(p, name)]


def _job(p, job) -> dict:
    """One job as the daemon holds it, the payload ``pend <job>`` prints; why it could not answer, when it could not."""
    try:
        answer = p.job(job)
    except Exception as exc:
        return {'status': 'unreachable', 'error': type(exc).__name__}
    return dict(answer) if isinstance(answer, dict) else {'status': 'unknown'}


def _snapshot(p, name=BETA) -> dict:
    """One agent as tmux, the kernel, the daemon's record and the native session show it right now."""
    import omp_project_model
    owned, row, record = _owned(p, name), _row(p, name), p.checkpoint(name)
    binding, checkpoint = (record or {}).get('binding') or {}, (record or {}).get('checkpoint') or {}
    try:
        live = omp_project_model.observe(p, name) or {}
        history, error = _history(p, name), None
    except (OSError, ValueError, KeyError) as exc:
        live, history, error = {}, [], type(exc).__name__
    session, source = ((live.get('session_id'), 'live') if live.get('session_id')
                       else (checkpoint.get('session_id'), 'record') if checkpoint.get('session_id')
                       else (None, None))
    return dict(
        pane=owned['pane'], panes=owned['panes'], worker=owned['worker'], birth=owned['birth'],
        children=owned['children'], launch=owned['launch'], managed=owned['managed'],
        state=row.get('state'), reason=row.get('reason'), mode=row.get('mode'),
        phase=(record or {}).get('phase'), owner=binding.get('owner'), born_at=binding.get('born_at'),
        daemon=binding.get('daemon'), epoch=binding.get('binding'), record_launch=binding.get('launch'),
        record_session=checkpoint.get('session_id'), leaf=checkpoint.get('leaf_id'),
        history_leaf=checkpoint.get('history_leaf_id'), fingerprint=checkpoint.get('fingerprint'),
        record_sha=_sha(record),
        live_pid=live.get('pid'), live_session=live.get('session_id'), live_idle=live.get('idle'),
        session=session, session_from=source, history=history, history_error=error, history_sha=_sha(history),
        requests=len(p.loop.history(name)))


def _evidence(snapshot) -> dict:
    """A snapshot for the timeline: everything but the conversation itself."""
    return {key: value for key, value in snapshot.items() if key != 'history'} | {'history': len(snapshot['history'])}


def _pick(snapshot, keys) -> dict:
    return {key: snapshot[key] for key in keys}


def _inconsistent(snapshot) -> str | None:
    """Why the cached residency state claims something the processes and the record do not support; ``None`` when they agree.

    A state that claims nothing (unknown, waking, blocked, a daemon that cannot answer) always agrees.
    """
    state, children = snapshot['state'], snapshot['children']
    if state == 'resident':
        return None if len(children) == 1 else 'resident without exactly one native child'
    if state == 'cold':
        return 'cold with a native child' if children else None
    if state == 'hibernated':
        if children or not snapshot['worker']:
            return 'hibernated with a native child' if children else 'hibernated without a worker'
        if (snapshot['owner'], snapshot['born_at']) != (snapshot['worker'], snapshot['birth']):
            return 'hibernated for a worker its record does not name'
    return None


def _settled(p, trace, name=BETA) -> dict | None:
    """The agent once its cached state claims something the processes and the record support; ``None`` until then."""
    snapshot = _snapshot(p, name)
    if snapshot['state'] in CLAIMING_NOTHING or _inconsistent(snapshot):
        return None
    return snapshot


def _bound(p) -> int:
    """How long the panel may keep a cached state after its worker changed: one probe interval and a fixed grace."""
    return int((getattr(p, 'timing', None) or {}).get('probe_interval_s', 30)) + PROBE_GRACE_S


def _continued(before, after) -> str | None:
    """Why ``after`` is not ``before``'s native conversation grown by one task; ``None`` when it is."""
    if not after['session']:
        return 'the native session is unknown'
    if before['session'] and after['session'] != before['session']:
        return 'another native session'
    old, new = before['history'], after['history']
    if new[:len(old)] != old:
        return 'earlier history missing' if len(new) < len(old) else 'earlier history changed'
    return None if len(new) > len(old) else 'nothing was appended'


def _frame(p, pane, text='') -> dict:
    """What the pane shows: a fingerprint of its visible text, and whether ``text`` is on it. Evidence, never state."""
    if not pane:
        return dict(pane=None)
    try:
        shown = p.tmux('capture-pane', '-p', '-t', pane)
    except Exception as exc:
        return dict(pane=pane, captured=type(exc).__name__)
    return dict(pane=pane, lines=len(shown.splitlines()), frame=_sha(shown.splitlines()),
                shows=bool(text) and text in shown)


# -- waiting --------------------------------------------------------------------------------------

def _until(p, label, test, timeout):
    """The first truthy answer of ``test`` within ``timeout`` seconds; ``None`` when there was none.

    A wait that ends is evidence, not an exception: the caller logs what was observed instead.
    """
    try:
        return p.wait(label, test, timeout=timeout)
    except TimeoutError:
        return None


def _submit(p, trace, label) -> dict:
    """One real ask from alpha to beta and the job the CLI accepted for it."""
    token = uuid.uuid4().hex[:12]
    turn = p.loop.expect(BETA, token)
    process = p.ask(BETA, token)
    try:
        out, err = process.communicate(timeout=ASK_S)
    except subprocess.TimeoutExpired:
        trace.fail('ask_did_not_return', token=token)
    job = _first(r'accepted job=(\S+)', out)
    trace.log(f'{label}: ask', rc=process.returncode, job=job, target=_first(r'target=(\S+)', out))
    if process.returncode or not job:
        trace.fail('ask_refused', rc=process.returncode, out=_clip(out, 300), err=_clip(err, 300))
    trace.report['jobs'].append(job)
    return dict(token=token, turn=turn, job=job, before=len(p.loop.history(BETA, 'task')))


def _opened(p, trace, label, task) -> bool:
    """The task reached the model, exactly once."""
    if not _until(p, f'{label}: reached the model', lambda: task['turn'].state == 'open', SETTLE_S):
        return False
    requests = len(p.loop.history(BETA, 'task')) - task['before']
    if requests != 1:
        trace.fail('task_dispatched_more_than_once', job=task['job'], requests=requests)
    return True


def _task(p, trace, label) -> dict:
    """One mailbox task, running: a job the CLI accepted and one request at the model."""
    task = _submit(p, trace, label)
    if not _opened(p, trace, label, task):
        trace.fail('task_never_reached_the_model', job=task['job'], turn=task['turn'].state,
                   snapshot=_evidence(_snapshot(p)), ledger=_clip(p.loop.report()))
    return task


def _round(p, trace, label) -> dict:
    """One mailbox task through to its end: asked, answered, completed, receipted."""
    return _settle(p, trace, label, _task(p, trace, label))


def _arm_child(p, trace) -> dict:
    """A pidfd on beta's native child while a task holds it resident: its worker's son, the one the project's observer reports."""
    def proven():
        owned = _owned(p, BETA)
        if owned['worker'] and len(owned['children']) == 1:
            child = owned['children'][0]
            return _arm(p, child['pid'], child['birth'], 'child', parent=owned['worker'], name=BETA)
        return None

    armed = _until(p, 'child: native child proven', proven, SUCCESSOR_S)
    if armed is None:
        trace.fail('child_not_proven', snapshot=_evidence(_snapshot(p)))
    return armed


def _settle(p, trace, label, task) -> dict:
    """The held answer streams; then the job completes once, the caller gets one receipt and the reply is in the session."""
    import omp_project_model
    task['turn'].release.set()
    if not _until(p, f'{label}: answered', lambda: task['turn'].state == 'done', SETTLE_S):
        trace.fail('answer_never_finished', job=task['job'], turn=task['turn'].state)

    def completed():
        state = _job(p, task['job'])
        return state if state.get('status') == 'completed' else None

    final = _until(p, f'{label}: job completed', completed, SETTLE_S)
    if not final:
        trace.fail('job_not_completed', job=task['job'], observed=_job(p, task['job']))

    def receipts():
        found = omp_project_model.receipts(p, task['job'])
        return found if len(found) == 1 else None

    if not _until(p, f'{label}: one receipt', receipts, SETTLE_S):
        trace.fail('receipt_not_delivered_once', job=task['job'], receipts=len(omp_project_model.receipts(p, task['job'])))
    trace.log(f'{label}: settled', job=task['job'], completion_reason=final.get('completion_reason'),
              reply=_clip(final.get('reply') or '', 80), receipts=1)
    return final


def _resting(p, trace, label) -> dict:
    """Beta asleep by itself: no child, ``hibernated`` cached, and a record that names the worker observed now."""
    def at_rest():
        owned = _owned(p, BETA)
        if owned['worker'] and not owned['children'] and _row(p, BETA).get('state') == 'hibernated' and p.checkpoint(BETA):
            return _snapshot(p)
        return None

    rest = _until(p, f'{label}: beta at rest', at_rest, REST_S)
    if not rest:
        trace.fail('never_hibernated_by_itself', snapshot=_evidence(_snapshot(p)), ledger=_clip(p.loop.report()))
    wrong = _inconsistent(rest)
    if wrong:
        trace.fail('resting_state_inconsistent', inconsistent=wrong, snapshot=_evidence(rest))
    trace.log(f'{label}: at rest', snapshot=_evidence(rest), frame=_frame(p, rest['pane']))
    return rest


def _replaced(p, trace, before, samples) -> dict | None:
    """Beta's successor: a proven worker born after the fault, in its one live pane. The panel's answers meanwhile are kept."""
    owned, row = _owned(p, BETA), _row(p, BETA)
    sample = [row.get('state'), row.get('reason'), owned['live'], bool(owned['worker'])]
    if not samples or samples[-1][1:] != sample:
        samples.append([round(time.monotonic() - trace.started, 2), *sample])
    if not owned['worker'] or (owned['worker'], owned['birth']) == (before['worker'], before['birth']):
        return None
    return owned if _prove(p, owned['worker'], owned['birth'], 'worker', name=BETA) else None


def _successor_state(p, trace, label, before) -> dict:
    """The panel must let go of the dead worker within one probe interval; a successor's child must run the same session."""
    settled = _until(p, f'{label}: state of the successor', lambda: _settled(p, trace), _bound(p))
    now = _snapshot(p)
    trace.log(f'{label}: successor observed', snapshot=_evidence(now), frame=_frame(p, now['pane']),
              invalidates=settled is not None)
    if not settled:
        trace.note('cached_state_kept_for_a_replaced_worker', snapshot=_evidence(now), bound_s=_bound(p))
    if now['children']:
        def reported():
            snapshot = _snapshot(p)
            return snapshot if snapshot['live_session'] else None

        seen = _until(p, f'{label}: session of the successor child', reported, SUCCESSOR_S)
        if seen is None:
            trace.note('native_session_of_the_successor_unobserved', snapshot=_evidence(_snapshot(p)))
        elif seen['live_session'] != before['session']:
            trace.fail('blank_session', before=before['session'], successor=seen['live_session'])
    return now


def _after(p, trace, label, before, successor, task=None) -> dict:
    """One task after a transition: dispatched once, into the same conversation; then at rest with its own record."""
    task = task or _task(p, trace, f'{label}: task after')
    context = task['turn'].primary.shape.raw
    earlier = [text for role, text in before['history'] if role in ('user', 'assistant') and text]
    if earlier and not all(text in context for text in earlier):
        trace.note('earlier_turns_missing_from_the_model_context', job=task['job'], missing=[text[:24] for text in earlier if text not in context])
    _settle(p, trace, f'{label}: task after', task)
    after = _snapshot(p)
    trace.log(f'{label}: task after', job=task['job'], before=_evidence(before), after=_evidence(after),
              frame=_frame(p, after['pane'], task['turn'].token))
    wrong = _continued(before, after)
    if wrong:
        trace.fail('history_not_continued', how=wrong, before=before['session'], after=after['session'],
                   history=[len(before['history']), len(after['history'])])
    rest = _resting(p, trace, f'{label}: after')
    if (rest['owner'], rest['born_at'], rest['record_session']) != (successor['worker'], successor['birth'], before['session']):
        trace.fail('record_does_not_name_the_successor',
                   record=dict(owner=rest['owner'], born_at=rest['born_at'], session=rest['record_session']),
                   worker=[successor['worker'], successor['birth']])
    return rest


# -- stop and start again -------------------------------------------------------------------------

def _leftovers(p, old) -> dict:
    """What survives of the project after a stop: daemons, keepers, a server, the lease, the processes recorded before it."""
    alive = {(item.get('pid'), item.get('birth')) for item in p.processes() if item.get('state') != 'Z'}
    panes = _panes(p)
    return dict(daemons=_census(p, DAEMON), keepers=_census(p, KEEPER), lease=p.lease(),
                live_panes=sum(1 for row in panes or [] if not row['dead']), server=panes is not None,
                survived=[pid for pid, birth in old if (pid, birth) in alive])


def _stop(p, trace, label) -> dict:
    """A normal ``kill``: what the CLI answered, what the daemon recorded, and what is left of the project."""
    old, started = _project_pids(p), time.monotonic()
    result = p.stop()
    text = _text(result)
    fields, rc = _fields(result)
    report, _ = _json(p.paths.ccbd_dir / 'shutdown-report.json')
    refused = result is not None and (fields.get('kill_status') == 'refused' or fields.get('state') == 'worker_not_settled'
                                      or any(item.startswith('worker_not_settled') for item in _values(text, 'kill_warning')))
    verdict = dict(seconds=round(time.monotonic() - started, 1), rc=rc, answered=result is not None, refused=refused,
                   kill_status=fields.get('kill_status'), state=fields.get('state'), forced=fields.get('forced'),
                   warnings=_values(text, 'kill_warning'),
                   shutdown_report={key: report.get(key) for key in ('status', 'forced', 'trigger', 'reason', 'failure_reason')} if report else None,
                   left=_leftovers(p, old))
    trace.log(label, **verdict)
    return verdict


def _assert_stopped(p, trace, verdict, *, was_mounted=True) -> None:
    """A graceful stop ends the whole project, or is refused with a worker's own reason; it is never forced."""
    left = verdict['left']
    if verdict['refused']:
        trace.note('graceful_stop_refused', blocked=True, warnings=verdict['warnings'], state=verdict['state'], lease=left['lease'])
        return
    forced = verdict['forced'] == 'true' or (verdict['shutdown_report'] or {}).get('forced') is True
    if forced:
        trace.fail('stop_forced', forced=verdict['forced'], shutdown_report=verdict['shutdown_report'])
    if was_mounted and not verdict['answered']:
        trace.fail('stop_did_not_answer', left=left)
    if left['daemons'] or left['keepers'] or left['lease'].get('mount_state') == 'mounted' or left['survived'] or left['live_panes']:
        trace.fail('project_outlived_the_stop', left=left)
    if verdict['answered'] and (verdict['kill_status'] != 'ok' or verdict['state'] != 'unmounted'):
        trace.note('stop_answer_unexpected', kill_status=verdict['kill_status'], state=verdict['state'])


def _graceful(p, trace, label) -> None:
    """The normal stop after a fault: clean and never forced, or refused, which is a blocker with the worker's reason."""
    _assert_stopped(p, trace, _stop(p, trace, label))


def _owner(p, old) -> dict | None:
    """The project mounted again by exactly one daemon, each agent with one live pane of a proven worker born after the stop."""
    lease = p.lease()
    pid = lease.get('ccbd_pid')
    if not p.mounted() or lease.get('mount_state') != 'mounted' or _census(p, DAEMON) != [pid] or _stat(pid) is None:
        return None
    agents = {name: _owned(p, name) for name in (ALPHA, BETA)}
    for name, owned in agents.items():
        if (owned['live'] != 1 or not owned['worker'] or (owned['worker'], owned['birth']) == tuple(old[name])
                or owned['managed'] != 'ccbd' or owned['project'] != lease.get('project_id')
                or not _prove(p, owned['worker'], owned['birth'], 'worker', name=name)):
            return None
    return dict(ccbd_pid=pid, birth=_stat(pid)[1], generation=lease.get('generation'), project=lease.get('project_id'),
                workers={name: [owned['worker'], owned['birth']] for name, owned in agents.items()})


# -- restart(p) -----------------------------------------------------------------------------------

def _busy_restart(p, trace) -> None:
    """``restart beta`` while its task runs: refused before anything is touched."""
    task = _task(p, trace, 'restart: task')
    before = _snapshot(p)
    result = p.run('restart', BETA, timeout=RESTART_S)
    text = _text(result)
    fields, _ = _fields(result)
    blockers = _values(text, 'blocker')
    trace.log('restart: busy beta', rc=result.returncode, restart_status=fields.get('restart_status'),
              reason=fields.get('reason'), blockers=blockers)
    if result.returncode == 0 or fields.get('restart_status') != 'blocked' or not blockers:
        trace.fail('restart_of_a_busy_pane_was_not_refused', rc=result.returncode,
                   restart_status=fields.get('restart_status'), answer=_clip(text, 500))
    after = _snapshot(p)
    if _pick(after, ('pane', 'worker', 'birth', 'children')) != _pick(before, ('pane', 'worker', 'birth', 'children')):
        trace.fail('refused_restart_touched_the_pane', before=_evidence(before), after=_evidence(after))
    _settle(p, trace, 'restart: task', task)


def _restart(p, trace) -> None:
    """``restart beta`` on a resting worker: the old worker and its record go; a successor binds the same session again."""
    rest = _resting(p, trace, 'restart: at rest')
    result = p.run('restart', BETA, timeout=RESTART_S)
    text = _text(result)
    fields, _ = _fields(result)
    trace.log('restart: idle beta', rc=result.returncode, **{key: fields.get(key) for key in (
        'restart_status', 'reason', 'old_runtime', 'new_runtime', 'restart_result')}, blockers=_values(text, 'blocker'))
    if result.returncode or fields.get('restart_status') != 'ok':
        trace.fail('restart_not_ok', blocked=fields.get('restart_status') == 'blocked', rc=result.returncode,
                   restart_status=fields.get('restart_status'), reason=fields.get('reason'), answer=_clip(text, 500))
    if not _until(p, 'restart: old worker gone', lambda: not _same(rest['worker'], rest['birth']), EXIT_S):
        trace.fail('old_worker_outlived_the_restart', snapshot=_evidence(_snapshot(p)))
    samples = []
    successor = _until(p, 'restart: successor', lambda: _replaced(p, trace, rest, samples), SUCCESSOR_S)
    if not successor:
        trace.fail('restart_left_no_worker', blocked=True, snapshot=_evidence(_snapshot(p)), ps=_ps(p),
                   daemon_log=_daemon_log(p))
    trace.log('restart: pane replaced', same_pane=successor['pane'] == rest['pane'], samples=samples)
    now = _snapshot(p)
    if now['phase'] and (now['owner'], now['born_at']) != (now['worker'], now['birth']):
        trace.fail('record_of_the_replaced_worker_left_behind', snapshot=_evidence(now))
    _successor_state(p, trace, 'restart', rest)
    _after(p, trace, 'restart', rest, successor)


def _reload_plan(p, trace, label) -> dict:
    """``reload --dry-run``: the daemon reads the config, plans, and changes nothing."""
    result = p.run('reload', '--dry-run', timeout=RELOAD_S)
    fields, _ = _fields(result)
    trace.log(label, rc=result.returncode, **{key: fields.get(key) for key in RELOAD_KEYS})
    if (result.returncode or fields.get('reload_status') != 'ok' or fields.get('dry_run') != 'true'
            or fields.get('mutation_enabled') != 'false' or fields.get('future_safe_to_apply') != 'true'):
        trace.fail('reload_dry_run_refused', rc=result.returncode, answer=_clip(_text(result), 500))
    return fields


def _sidebar_view_change(p) -> str:
    """The one change a reload applies here: ``comms_height``, a sidebar view field alone. The loader folds
    ``comms_height`` and its kind into the presentation record, and the planner plans that as view-only;
    ``[ui.sidebar]``'s ``width`` and its kind are topology, and a reload of those is refused."""
    lines = p.config_text().splitlines(keepends=True)
    height = next((index for index, line in enumerate(lines) if re.match(r'\s*comms_height\s*=', line)), None)
    current = _first(r'"(\d+)%"', lines[height]) if height is not None else None
    chosen = '21%' if current == '18%' else '18%'
    if height is not None:
        lines[height] = re.sub(r'=\s*"[^"]*"', f'= "{chosen}"', lines[height], count=1)
    else:
        start = next((index for index, line in enumerate(lines) if line.strip() == '[ui.sidebar]'), None)
        if start is None:
            lines.extend(['[ui.sidebar]\n', f'comms_height = "{chosen}"\n'])
        else:
            lines.insert(start + 1, f'comms_height = "{chosen}"\n')
    Path(os.path.realpath(p.root), '.ccb', 'ccb.config').write_text(''.join(lines))
    return chosen


def _reload(p, trace) -> None:
    """``reload --dry-run`` plans, ``reload`` applies a view-only change; neither may move a worker, a child, a record or the history."""
    before = _snapshot(p)
    _reload_plan(p, trace, 'reload: dry run')
    height = _sidebar_view_change(p)
    plan = _reload_plan(p, trace, 'reload: dry run of the change') if height else {}
    if height and plan.get('plan_class') != 'view_only_change':
        trace.note('view_change_not_a_view_only_change', plan_class=plan.get('plan_class'))
    result = p.run('reload', timeout=RELOAD_S)
    fields, _ = _fields(result)
    trace.log('reload: applied', rc=result.returncode, change=height, **{key: fields.get(key) for key in RELOAD_KEYS})
    if (result.returncode or fields.get('reload_status') not in ('ok', 'published', 'noop')
            or fields.get('mutation_enabled') != 'true'):
        trace.fail('reload_refused', rc=result.returncode, answer=_clip(_text(result), 500))
    def same_state():
        after = _snapshot(p)
        if any(before[key] != after[key] for key in ('pane', 'worker', 'birth', 'children', 'record_sha', 'history_sha', 'session')):
            trace.fail('reload_moved_a_worker', before=_evidence(before), after=_evidence(after))
        # Publishing a new service graph can invalidate the derived cache; only authenticated evidence rebuilds it.
        if _inconsistent(after):
            trace.fail('reload_published_inconsistent_state', after=_evidence(after))
        return after['state'] == before['state']

    if not _until(p, 'reload: residency revalidated', same_state, _bound(p)):
        trace.fail('reload_did_not_revalidate_residency', before=_evidence(before), after=_evidence(_snapshot(p)))


def _cycle(p, trace) -> None:
    """A normal stop; then the same project started again by one owner, with its jobs and its session; then stopped again."""
    before = _snapshot(p)
    old = {name: [_owned(p, name)['worker'], _owned(p, name)['birth']] for name in (ALPHA, BETA)}
    jobs = list(trace.report['jobs'])
    _assert_stopped(p, trace, _stop(p, trace, 'cycle: kill'))
    trace.stop()  # a refused stop leaves the project mounted: nothing may be started over it
    p.start()
    trace.log('cycle: started again')
    owner = _until(p, 'cycle: one owner mounted', lambda: _owner(p, old), START_S)
    if not owner:
        trace.fail('project_did_not_start_again', blocked=True, lease=p.lease(), daemons=_census(p, DAEMON), ps=_ps(p),
                   daemon_log=_daemon_log(p))
    trace.log('cycle: one owner', **owner)
    _until(p, 'cycle: agents observed', lambda: _settled(p, trace) and _settled(p, trace, ALPHA), START_S)
    now = _snapshot(p)
    trace.log('cycle: beta after the start', snapshot=_evidence(now), frame=_frame(p, now['pane']))
    if now['children'] and now['live_session'] and now['live_session'] != before['session']:
        trace.fail('blank_session', before=before['session'], successor=now['live_session'])
    for job in jobs:
        state, _ = _fields(p.run('pend', job, timeout=30))
        if state.get('status') != 'completed':
            trace.fail('job_lost_across_the_restart', job=job, observed=state.get('status'))
    trace.log('cycle: jobs kept', jobs=len(jobs))
    successor = _owned(p, BETA)
    if not successor['worker']:
        trace.fail('beta_has_no_worker_after_the_start', snapshot=_evidence(_snapshot(p)))
    _after(p, trace, 'cycle', before, successor)
    _assert_stopped(p, trace, _stop(p, trace, 'cycle: kill again'))


def restart(p):
    """The supported controls of a healthy project: restart, reload, a full stop and a start again, then the final stop."""
    trace = Trace(p, 'restart')
    try:
        trace.log('restart: begin', **_evidence(_snapshot(p)), ps=_ps(p))
        for stage in (_busy_restart, _restart, _reload, _cycle):
            stage(p, trace)
        return _passed(p, trace)
    except Exception as exc:
        exc.report = trace.report
        raise


# -- fault(p) -------------------------------------------------------------------------------------

def _child_loss(p, trace) -> None:
    """The native child of an idle resident worker is killed; the worker leaves with it and a successor restores the session."""
    for attempt in range(1, 4):
        task = _submit(p, trace, f'child: task {attempt}')
        if not _opened(p, trace, f'child: task {attempt}', task):
            trace.fail('task_never_reached_the_model', job=task['job'], turn=task['turn'].state,
                       snapshot=_evidence(_snapshot(p)), ledger=_clip(p.loop.report()))
        armed = _arm_child(p, trace)
        _settle(p, trace, f'child: task {attempt}', task)
        before = _snapshot(p)
        if before['state'] != 'resident' or before['children'] != [dict(pid=armed['pid'], birth=armed['birth'])]:
            _disarm(armed)  # the idle window closed first: a cooperative sleep is no fault
            trace.log(f'child: attempt {attempt} found the child already leaving')
        else:
            fired = _fire(armed, signal.SIGKILL)
            trace.log(f'child: SIGKILL through pidfd (attempt {attempt})', **fired, child=armed['pid'],
                      birth=armed['birth'], snapshot=_evidence(before))
            if fired['sent'] and _until(p, 'child: the worker left with its child',
                                        lambda: not _same(before['worker'], before['birth']), EXIT_S):
                break
            trace.log(f'child: attempt {attempt}: the worker stayed, its child was already leaving by itself')
        _resting(p, trace, 'child: between attempts')
    else:
        trace.fail('child_window_missed', timing=getattr(p, 'timing', None))
    samples = []
    successor = _until(p, 'child: successor', lambda: _replaced(p, trace, before, samples), SUCCESSOR_S)
    trace.log('child: pane replaced', replaced=successor is not None,
              same_pane=bool(successor and successor['pane'] == before['pane']), samples=samples)
    if not successor:
        trace.fail('pane_never_replaced', blocked=True, samples=samples, daemon_log=_daemon_log(p))
    now = _snapshot(p)
    if now['requests'] != before['requests']:
        trace.fail('model_request_without_a_task', requests=now['requests'] - before['requests'], ledger=_clip(p.loop.report()))
    _successor_state(p, trace, 'child', before)
    _after(p, trace, 'child', before, successor)


def _daemon_loss(p, trace) -> None:
    """The mounted daemon is killed: the keeper's successor must take the sleeping workers as they are, waking none."""
    _round(p, trace, 'ccbd: task')
    rest = _resting(p, trace, 'ccbd: at rest')
    alpha = _owned(p, ALPHA)
    lease = p.lease()
    pid = lease.get('ccbd_pid')
    stat = _stat(pid) if isinstance(pid, int) else None
    armed = None if stat is None or lease.get('mount_state') != 'mounted' or _census(p, DAEMON) != [pid] else _arm(p, pid, stat[1], 'ccbd')
    if armed is None:
        trace.fail('daemon_not_proven', lease=lease, daemons=_census(p, DAEMON))
    fired = _fire(armed, signal.SIGKILL)
    trace.log('ccbd: SIGKILL through pidfd', **fired, pid=pid, birth=armed['birth'], generation=lease.get('generation'))

    def remounted(samples):
        lease, state = p.lease(), _row(p, BETA).get('state')
        sample = [lease.get('mount_state'), lease.get('ccbd_pid'), state]
        if not samples or samples[-1][1:] != sample:
            samples.append([round(time.monotonic() - trace.started, 2), *sample])
        owner = lease.get('ccbd_pid')
        return dict(ccbd_pid=owner, generation=lease.get('generation')) if (
            lease.get('mount_state') == 'mounted' and isinstance(owner, int) and owner != pid and _stat(owner)) else None

    samples = []
    owner = _until(p, 'ccbd: the keeper started a successor', lambda: remounted(samples), DAEMON_S)
    trace.log('ccbd: successor daemon', mounted=owner is not None, samples=samples, ps=_ps(p))
    if not owner:
        trace.fail('daemon_not_restarted', blocked=True, samples=samples, lease=p.lease(), daemons=_census(p, DAEMON),
                   keeper_log=_keeper_log(p), daemon_log=_daemon_log(p))
    if _census(p, DAEMON) != [owner['ccbd_pid']]:
        trace.fail('more_than_one_daemon', daemons=_census(p, DAEMON))
    _until(p, 'ccbd: workers observed again', lambda: _settled(p, trace) and _settled(p, trace, ALPHA), REST_S)
    now, alpha_now = _snapshot(p), _owned(p, ALPHA)
    trace.log('ccbd: after the successor daemon', snapshot=_evidence(now), alpha=alpha_now)
    if (now['worker'], now['birth']) != (rest['worker'], rest['birth']) or now['children']:
        trace.fail('successor_daemon_moved_the_sleeping_worker', before=_evidence(rest), after=_evidence(now))
    if (alpha_now['worker'], alpha_now['birth']) != (alpha['worker'], alpha['birth']):
        trace.note('successor_daemon_replaced_alpha', before=alpha, after=alpha_now)
    kept = ('phase', 'owner', 'born_at', 'record_session', 'leaf', 'history_leaf', 'fingerprint')
    if any(now[key] != rest[key] for key in kept):
        trace.fail('record_of_the_sleeping_worker_changed', before=_pick(rest, kept), after=_pick(now, kept))
    trace.log('ccbd: the record under the successor daemon', daemon=[rest['daemon'], now['daemon']],
              epoch=[rest['epoch'], now['epoch']], adopted=isinstance(now['daemon'], int) and isinstance(rest['daemon'], int)
              and now['daemon'] > rest['daemon'])
    if now['requests'] != rest['requests']:
        trace.fail('model_request_without_a_task', requests=now['requests'] - rest['requests'], ledger=_clip(p.loop.report()))
    _after(p, trace, 'ccbd', rest, now)


def _stranded(p, trace, rest, task) -> None:
    """The successor was never authenticated: the task stays queued, nothing is dispatched, the record still names the worker that left."""
    queue, _ = _fields(p.run('queue', BETA, '--detail', timeout=30))
    job, _ = _fields(p.run('pend', task['job'], timeout=30))
    now = _snapshot(p)
    trace.log('worker: wake refused', state=now['state'], reason=now['reason'], job=task['job'],
              queue={key: queue.get(key) for key in ('queue_depth', 'pending_reply_count', 'active_inbound_event_id', 'runtime_state')},
              observed={key: job.get(key) for key in ('status', 'completion_reason')}, snapshot=_evidence(now))
    if task['turn'].state != 'pending' or now['requests'] != rest['requests']:
        trace.fail('task_dispatched_without_an_authenticated_worker', turn=task['turn'].state,
                   requests=now['requests'] - rest['requests'], ledger=_clip(p.loop.report()))
    p.loop.abandon(task['turn'], 'the successor worker was never authenticated: the queue head was never claimed')
    trace.note('successor_not_authenticated', blocked=True, state=now['state'], reason=now['reason'],
               job=task['job'], job_status=job.get('status'), record_owner=now['owner'], successor=now['worker'])


def _worker_loss(p, trace) -> None:
    """A hibernated worker exits and another takes its pane: nothing may call the successor hibernated unproven, dispatch on the
    dead worker's record, open a blank session, or stop the project by force."""
    _round(p, trace, 'worker: task')
    rest = _resting(p, trace, 'worker: at rest')
    armed = _arm(p, rest['worker'], rest['birth'], 'worker', name=BETA)
    if armed is None:
        trace.fail('worker_not_proven', snapshot=_evidence(rest))
    fired = _fire(armed, signal.SIGTERM)
    trace.log('worker: SIGTERM through pidfd', **fired, worker=rest['worker'], birth=rest['birth'], snapshot=_evidence(rest))
    samples = []
    successor = _until(p, 'worker: successor', lambda: _replaced(p, trace, rest, samples), SUCCESSOR_S)
    trace.log('worker: pane replaced', replaced=successor is not None,
              same_pane=bool(successor and successor['pane'] == rest['pane']),
              record=_pick(_snapshot(p), ('phase', 'owner', 'born_at', 'record_sha')), samples=samples)
    if not successor:
        trace.fail('pane_never_replaced', blocked=True, samples=samples, daemon_log=_daemon_log(p))
    _successor_state(p, trace, 'worker', rest)
    now = _snapshot(p)
    if now['requests'] != rest['requests']:
        trace.fail('model_request_without_a_task', requests=now['requests'] - rest['requests'], ledger=_clip(p.loop.report()))
    task = _submit(p, trace, 'worker: task after')
    if _opened(p, trace, 'worker: task after', task):
        trace.log('worker: the successor was authenticated and work resumed', job=task['job'])
        _after(p, trace, 'worker', rest, successor, task)
    else:
        _stranded(p, trace, rest, task)
    _graceful(p, trace, 'worker: stop')


def _passed(p, trace) -> dict:
    """Nothing was noted against the scenario, and every model request of it is accounted for."""
    trace.stop()
    try:
        p.loop.settle()
    except AssertionError as exc:
        trace.fail('model_requests_not_accounted_for', detail=_clip(str(exc)))
    trace.report['verdict'] = 'ok'
    trace.log(f"{trace.report['scenario']}: passed", jobs=len(trace.report['jobs']))
    return trace.report


def fault(p):
    """One fault at a time into a proven process of the project (``p.fault``, or all three, ``worker`` last), then the verdict."""
    trace = Trace(p, 'fault')
    chosen = getattr(p, 'fault', None)
    try:
        if chosen not in (None, *FAULTS):
            raise ValueError(f'fault must be one of {FAULTS} or absent, not {chosen!r}')
        trace.log('fault: begin', **_evidence(_snapshot(p)), ps=_ps(p))
        for name, stage in zip(FAULTS, (_child_loss, _daemon_loss, _worker_loss)):
            if chosen in (None, name):
                trace.report['stages'] = trace.report.get('stages', []) + [name]
                stage(p, trace)
        return _passed(p, trace)
    except Exception as exc:
        exc.report = trace.report
        raise


__all__ = ['RecoveryBlocked', 'RecoveryFailed', 'fault', 'restart']
