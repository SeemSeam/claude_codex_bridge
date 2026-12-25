"""Supervision of a crashed OMP Worker pane: its successor is committed ready by proof alone.

Residency owns what the proof means (``omp_recovery.prepare``/``arm``/``verify``); these tests stand in for
it and hold supervision to its side of the contract. The intent is captured before the respawn, the
successor is never attached healthy before it is verified, a pending one never turns healthy by time and
is never respawned again, and a pane residency grants no intent keeps the generic stability window.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace
import sys

import pytest

from agents.models import (
    AgentRuntime,
    AgentSpec,
    AgentState,
    PermissionMode,
    ProjectConfig,
    QueuePolicy,
    RestoreMode,
    RuntimeMode,
    WorkspaceMode,
)
from ccbd.services.dispatcher import JobDispatcher
from ccbd.services.registry import AgentRegistry
from ccbd.services.runtime import RuntimeService
from ccbd.supervision import RuntimeSupervisionLoop, SupervisionEventStore
from project.ids import compute_project_id
from project.resolver import bootstrap_project
from provider_core.contracts import ProviderSessionBinding
from storage.paths import PathLayout

pytestmark = pytest.mark.skipif(sys.platform != 'linux', reason='dedicated OMP Worker panes exist on Linux only')

AGENT = 'omp'
STARTED = '2026-03-18T00:00:10Z'


def _config() -> ProjectConfig:
    agents = {
        AGENT: AgentSpec(
            name=AGENT,
            provider=AGENT,
            target='.',
            workspace_mode=WorkspaceMode.GIT_WORKTREE,
            workspace_root=None,
            runtime_mode=RuntimeMode.PANE_BACKED,
            restore_default=RestoreMode.AUTO,
            permission_default=PermissionMode.MANUAL,
            queue_policy=QueuePolicy.SERIAL_PER_AGENT,
            env={'CCB_RESIDENCY': 'ondemand'},
        )
    }
    return ProjectConfig(version=2, default_agents=(AGENT,), agents=agents)


class _ReplacingSession:
    """The pane's session: its worker died, and the first ensure respawns a successor in the same pane."""

    def __init__(self, log: list[str]) -> None:
        self.pane_id = '%41'
        self.terminal = 'tmux'
        self.fake_session_id = 'omp-session'
        self.fake_session_path = None
        self.ensure_calls = 0
        self.fail = False
        self._log = log

    def ensure_pane(self):
        self.ensure_calls += 1
        self._log.append('respawn')
        if self.fail:
            return False, 'pane_dead'
        return True, self.pane_id


@pytest.fixture
def residency(monkeypatch):
    """A stand-in for residency's ``omp_recovery``: what it is asked, what the successor answers."""
    import ccbd.services.dispatcher_runtime.residency_runtime as package

    calls = SimpleNamespace(intent=None, answer=None, log=[], verified=[], armed=[])
    module = ModuleType('omp_recovery')

    def prepare(dispatcher, runtime, session):
        calls.log.append('prepare')
        return calls.intent

    def arm(session, intent):
        calls.armed.append(intent)

    def verify(dispatcher, refreshed, intent):
        calls.log.append('verify')
        calls.verified.append(refreshed)
        if isinstance(calls.answer, BaseException):
            raise calls.answer
        return None

    module.prepare, module.arm, module.verify = prepare, arm, verify
    monkeypatch.setattr(package, 'omp_recovery', module, raising=False)
    monkeypatch.delenv('CCB_OMP_EXECUTION_MODE', raising=False)
    return calls


class _Project:
    """One mounted OMP Worker pane whose worker is dead, its supervision loop, and two clocks.

    ``wall`` is what supervision and the registry see; ``mono`` is what the retained recovery's window runs
    on, and a wait for the successor's endpoint moves it instead of time.
    """

    def __init__(self, tmp_path: Path, monkeypatch, residency) -> None:
        root = tmp_path / 'repo-omp-worker-recovery'
        root.mkdir()
        ctx = bootstrap_project(root)
        self.layout = PathLayout(root)
        self.config = _config()
        self.registry = AgentRegistry(self.layout, self.config)
        self.session = _ReplacingSession(residency.log)
        self.now = {'wall': STARTED, 'mono': 0.0}
        self.service = RuntimeService(
            self.layout,
            self.registry,
            ctx.project_id,
            session_bindings={
                AGENT: ProviderSessionBinding(
                    provider=AGENT,
                    load_session=lambda root, instance: self.session if instance in {None, AGENT} else None,
                    session_id_attr='fake_session_id',
                    session_path_attr='fake_session_path',
                )
            },
            clock=lambda: self.now['wall'],
        )
        helper = self.service._omp_recovery
        monkeypatch.setattr(helper, '_monotonic', lambda: self.now['mono'])
        monkeypatch.setattr(helper, '_sleep', lambda seconds: self.now.__setitem__('mono', self.now['mono'] + seconds))
        self.notified: list[str] = []
        self.service.bind_recovery_dispatcher(
            SimpleNamespace(_residency=SimpleNamespace(notify=self.notified.append))
        )
        self.registry.upsert(
            AgentRuntime(
                agent_name=AGENT,
                state=AgentState.DEGRADED,
                pid=101,
                started_at='2026-03-18T00:00:00Z',
                last_seen_at='2026-03-18T00:00:00Z',
                runtime_ref=None,
                session_ref=None,
                workspace_path=str(self.layout.workspace_path(AGENT)),
                project_id=ctx.project_id,
                backend_type='tmux',
                queue_depth=0,
                socket_path=None,
                health='pane-dead',
                provider=AGENT,
                terminal_backend='tmux',
                pane_id='%41',
                active_pane_id=None,
                pane_state='dead',
                tmux_socket_path='/tmp/project.sock',
                managed_by='ccbd',
            )
        )
        self.loop = RuntimeSupervisionLoop(
            project_id=ctx.project_id,
            layout=self.layout,
            config=self.config,
            registry=self.registry,
            runtime_service=self.service,
            clock=lambda: self.now['wall'],
            generation_getter=lambda: 7,
        )

    def runtime(self) -> AgentRuntime:
        return self.registry.get(AGENT)

    def events(self) -> list:
        return SupervisionEventStore(self.layout).read_all()

    def crash_again(self, *, wall: str) -> None:
        """The health monitor's view of a pane whose worker died: dead, and nothing active in it."""
        self.now['wall'] = wall
        self.registry.upsert_authority(
            replace(
                self.runtime(),
                state=AgentState.DEGRADED,
                health='pane-dead',
                pane_state='dead',
                active_pane_id=None,
            )
        )


def test_a_verified_successor_commits_ready_at_once_and_only_after_its_proof(tmp_path, monkeypatch, residency):
    residency.intent = object()
    project = _Project(tmp_path, monkeypatch, residency)

    assert project.loop.reconcile_once() == {AGENT: 'healthy'}

    runtime = project.runtime()
    assert (runtime.state, runtime.health, runtime.reconcile_state) == (AgentState.IDLE, 'healthy', 'steady')
    assert runtime.restart_count == 1
    # Authentication is evidence the successor is ready, not evidence the crashes stopped: the count stays.
    assert runtime.recovery_failure_count == 1
    events = project.events()
    assert [event.event_kind for event in events] == ['recover_started', 'recover_succeeded']
    assert events[1].details == {'restart_count': 1, 'verified': 'omp-worker-successor', 'verified_after_s': 0.0}
    # Captured before the respawn; the only row the proof ever saw was the unverified one.
    assert residency.log == ['prepare', 'respawn', 'verify']
    seen = residency.verified
    assert [(row.state, row.health, row.reconcile_state) for row in seen] == [
        (AgentState.DEGRADED, 'recovering', 'probing')
    ]
    assert project.notified == [AGENT]
    assert project.session.ensure_calls == 1
    assert project.service._omp_recovery._retained == {}

    assert project.loop.reconcile_once() == {AGENT: 'healthy'}
    assert len(residency.verified) == 1
    assert project.notified == [AGENT]


def test_a_pending_successor_never_turns_healthy_by_time_and_is_never_respawned(tmp_path, monkeypatch, residency):
    residency.intent = object()
    residency.answer = ConnectionError('worker_starting')
    project = _Project(tmp_path, monkeypatch, residency)

    assert project.loop.reconcile_once() == {AGENT: 'recovering'}

    runtime = project.runtime()
    assert (runtime.state, runtime.health, runtime.reconcile_state) == (AgentState.DEGRADED, 'recovering', 'probing')
    assert [event.event_kind for event in project.events()] == ['recover_started', 'recover_probing']
    assert len(residency.verified) > 1  # the first verification waited for the endpoint to start

    # Two minutes on, the generic probe would pass on time alone. Without a proof it does not.
    project.now['wall'] = '2026-03-18T00:02:10Z'
    project.service.patch_runtime_state(runtime, last_seen_at='2026-03-18T00:02:09Z')
    assert project.loop.reconcile_once() == {AGENT: 'recovering'}
    assert project.runtime().state is AgentState.DEGRADED
    assert residency.log.count('prepare') == 1
    assert project.session.ensure_calls == 1

    # Its window over with nothing proven, the pane is blocked: never promoted, and not respawned either.
    project.now['mono'] = 200.0
    assert project.loop.reconcile_once() == {AGENT: 'provider-recovery-blocked'}
    blocked = project.runtime()
    assert (blocked.state, blocked.reconcile_state) == (AgentState.DEGRADED, 'blocked')
    assert 'unverified after 90s: worker_starting' in blocked.last_failure_reason
    assert project.events()[-1].event_kind == 'recover_blocked'
    assert project.session.ensure_calls == 1
    assert project.notified == []
    assert project.service._omp_recovery._retained == {}


def test_a_daemon_replacement_cannot_promote_an_unverified_successor_by_time(tmp_path, monkeypatch, residency):
    residency.intent = object()
    residency.answer = ConnectionError('worker_starting')
    project = _Project(tmp_path, monkeypatch, residency)
    assert project.loop.reconcile_once() == {AGENT: 'recovering'}

    project.service.release_omp_recovery(AGENT)  # a replacement daemon has no in-memory proof
    project.now['wall'] = '2026-03-18T00:02:10Z'
    project.service.patch_runtime_state(project.runtime(), last_seen_at='2026-03-18T00:02:09Z')

    assert project.loop.reconcile_once() == {AGENT: 'provider-recovery-blocked'}
    assert project.runtime().state is AgentState.DEGRADED
    assert 'no retained recovery' in project.runtime().last_failure_reason
    assert project.session.ensure_calls == 1
    assert project.notified == []


def test_a_pending_successor_is_committed_by_a_later_proof_without_another_respawn(tmp_path, monkeypatch, residency):
    residency.intent = object()
    residency.answer = ConnectionError('worker_starting')
    project = _Project(tmp_path, monkeypatch, residency)

    assert project.loop.reconcile_once() == {AGENT: 'recovering'}
    residency.answer = None
    project.now['wall'] = '2026-03-18T00:00:40Z'
    project.now['mono'] = 30.0

    assert project.loop.reconcile_once() == {AGENT: 'healthy'}

    runtime = project.runtime()
    assert (runtime.state, runtime.reconcile_state) == (AgentState.IDLE, 'steady')
    assert (runtime.restart_count, runtime.recovery_failure_count) == (1, 1)
    assert [event.event_kind for event in project.events()] == [
        'recover_started', 'recover_probing', 'recover_succeeded',
    ]
    assert residency.log.count('prepare') == 1
    assert project.session.ensure_calls == 1
    assert project.notified == [AGENT]


def test_a_refused_successor_is_blocked_without_another_respawn(tmp_path, monkeypatch, residency):
    residency.intent = object()
    residency.answer = RuntimeError('resume_mismatch')
    project = _Project(tmp_path, monkeypatch, residency)

    assert project.loop.reconcile_once() == {AGENT: 'provider-recovery-blocked'}

    runtime = project.runtime()
    assert (runtime.state, runtime.reconcile_state) == (AgentState.DEGRADED, 'blocked')
    assert (runtime.restart_count, runtime.recovery_failure_count) == (1, 1)
    assert 'refused: resume_mismatch' in runtime.last_failure_reason
    assert [event.event_kind for event in project.events()] == ['recover_started', 'recover_blocked']
    assert residency.verified and residency.verified[0].state is AgentState.DEGRADED
    assert project.session.ensure_calls == 1
    assert project.notified == []
    assert project.service._omp_recovery._retained == {}


def test_a_respawn_that_failed_proves_nothing_and_its_retry_reuses_the_intent(tmp_path, monkeypatch, residency):
    intent = object()
    residency.intent = intent
    project = _Project(tmp_path, monkeypatch, residency)
    project.session.fail = True

    assert project.loop.reconcile_once() == {AGENT: 'pane-dead'}

    # No successor runs, so nothing was verified and the pane is an ordinary failed attempt again.
    assert residency.log == ['prepare', 'respawn']
    assert residency.verified == []
    assert project.runtime().reconcile_state == 'degraded'
    assert AGENT in project.service._omp_recovery._retained

    # The retry respawns under the intent already held, with the pane's cold replacement command armed again.
    project.session.fail = False
    residency.intent = None
    project.now['wall'] = '2026-03-18T00:01:00Z'
    assert project.loop.reconcile_once() == {AGENT: 'healthy'}
    assert residency.armed == [intent]
    assert residency.verified[0].reconcile_state == 'probing'
    assert (project.runtime().state, project.runtime().recovery_failure_count) == (AgentState.IDLE, 2)
    assert project.service._omp_recovery._retained == {}


def test_a_pane_residency_grants_no_intent_keeps_the_generic_stability_window(tmp_path, monkeypatch, residency):
    residency.intent = None
    project = _Project(tmp_path, monkeypatch, residency)

    assert project.loop.reconcile_once() == {AGENT: 'recovering'}
    assert residency.log == ['prepare', 'respawn']
    assert residency.verified == []
    assert project.notified == []

    project.now['wall'] = '2026-03-18T00:01:50Z'
    project.service.patch_runtime_state(project.runtime(), last_seen_at='2026-03-18T00:01:49Z')
    assert project.loop.reconcile_once() == {AGENT: 'healthy'}

    runtime = project.runtime()
    assert (runtime.state, runtime.reconcile_state, runtime.recovery_failure_count) == (AgentState.IDLE, 'steady', 0)
    assert project.events()[-1].details == {'restart_count': 1, 'stable_after_s': 90}


def test_a_rapid_repeat_crash_counts_and_one_after_a_stable_window_starts_afresh(tmp_path, monkeypatch, residency):
    residency.intent = object()
    project = _Project(tmp_path, monkeypatch, residency)
    assert project.loop.reconcile_once() == {AGENT: 'healthy'}
    assert project.runtime().recovery_failure_count == 1

    # Twenty seconds after its verified successor: a repeat crash, counted on top of the last one.
    project.crash_again(wall='2026-03-18T00:00:30Z')
    assert project.loop.reconcile_once() == {AGENT: 'healthy'}
    assert (project.runtime().restart_count, project.runtime().recovery_failure_count) == (2, 2)

    # The next successor stayed up past the stability window: what follows is a first attempt again.
    project.crash_again(wall='2026-03-18T00:03:00Z')
    assert project.loop.reconcile_once() == {AGENT: 'healthy'}
    assert (project.runtime().restart_count, project.runtime().recovery_failure_count) == (3, 1)
    assert project.session.ensure_calls == 3


def test_a_retained_intent_is_reused_rearmed_and_voided_by_a_planned_launch(tmp_path, monkeypatch, residency):
    residency.intent = object()
    project = _Project(tmp_path, monkeypatch, residency)
    helper = project.service._omp_recovery
    runtime = project.runtime()
    session = _ReplacingSession([])

    intent = helper.prepare(runtime, session)
    assert intent is residency.intent
    assert residency.armed == []

    # Its successor is attached and still answers nothing; residency prepares nothing more: what is held
    # is used again, with the window still running from the first capture and the cold command armed.
    residency.intent = None
    project.now['mono'] = 12.0
    from ccbd.services.runtime_recovery_policy import OMP_SUCCESSOR_PROOF_PENDING

    pending = replace(runtime, state=AgentState.DEGRADED, health='recovering', reconcile_state='probing',
                      last_failure_reason=OMP_SUCCESSOR_PROOF_PENDING)
    assert helper.prepare(pending, session) is intent
    assert residency.armed == [intent]
    assert helper._retained[AGENT].started_at == 0.0

    # That successor gone and the pane dead again: the next one gets a window of its own, same intent.
    project.now['mono'] = 40.0
    assert helper.prepare(runtime, session) is intent
    assert residency.armed == [intent, intent]
    assert helper._retained[AGENT].started_at == 40.0

    # A successor in another pane is not this recovery's: the intent does not follow it.
    assert helper.prepare(replace(runtime, pane_id='%99'), session) is None
    assert helper._retained == {}

    # And a launch of the mount transaction replaces the pane outright: nothing stays to be verified.
    residency.intent = object()
    assert helper.prepare(runtime, session) is residency.intent
    started, attempt_id = project.service.begin_mount_attempt(runtime, attempted_at='2026-03-18T00:00:20Z')
    _attached, applied = project.service.attach_mount_attempt_authority(
        agent_name=AGENT,
        attempt_id=attempt_id,
        workspace_path=runtime.workspace_path,
        backend_type='tmux',
        pane_id='%41',
        active_pane_id='%41',
        pane_state='alive',
    )
    assert applied is True
    assert helper._retained == {}
    assert started.mount_attempt_id == attempt_id


def test_the_dispatcher_binds_itself_as_the_recovery_authority_of_its_runtime_service(tmp_path):
    project_root = tmp_path / 'repo-omp-recovery-binding'
    project_root.mkdir()
    config_dir = project_root / '.ccb'
    config_dir.mkdir()
    (config_dir / 'ccb.config').write_text('cmd; demo:fake\n', encoding='utf-8')
    layout = PathLayout(project_root)
    config = _config()
    registry = AgentRegistry(layout, config)
    runtime_service = RuntimeService(layout, registry, compute_project_id(project_root))

    dispatcher = JobDispatcher(
        layout,
        config,
        registry,
        runtime_service=runtime_service,
        clock=lambda: STARTED,
    )

    assert runtime_service._omp_recovery._dispatcher is dispatcher
    assert dispatcher._runtime_service is runtime_service
