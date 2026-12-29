from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
import subprocess
import threading
from types import SimpleNamespace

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
from ccbd.api_models import DeliveryScope, JobStatus, MessageEnvelope, TargetKind
from ccbd.app import CcbdApp
from ccbd.services.dispatcher import DispatchError, JobDispatcher
from ccbd.services.dispatcher_runtime.callbacks import repair_callback_edges
from ccbd.services.dispatcher_runtime.cancel_flags import cancel_flag_path
from ccbd.services.dispatcher_runtime.finalization_runtime.persistence import persist_terminal_completion
from ccbd.services.dispatcher_runtime.polling_service import _validate_provider_completion_decision
from ccbd.services.dispatcher_runtime.reply_delivery import prepare_reply_deliveries
from ccbd.services.job_heartbeat import JobHeartbeatService
from ccbd.services.registry import AgentRegistry
from completion.models import (
    CompletionConfidence,
    CompletionCursor,
    CompletionDecision,
    CompletionItem,
    CompletionItemKind,
    CompletionSourceKind,
    CompletionStatus,
)
from completion.tracker import CompletionTrackerService
from heartbeat import HeartbeatPolicy, HeartbeatStateStore
from mailbox_kernel import (
    InboundEventRecord,
    InboundEventStatus,
    InboundEventStore,
    InboundEventType,
    MailboxState,
    MailboxStore,
)
from message_bureau import (
    AttemptState,
    AttemptStore,
    CallbackEdgeRecord,
    CallbackEdgeState,
    CallbackEdgeStore,
    MessageBureauFacade,
    MessageState,
    MessageStore,
    ReplyStore,
    ReplyTerminalStatus,
)
from message_bureau.reply_payloads import delivery_job_id_from_payload
from project.ids import compute_project_id
from project.resolver import ProjectContext
from provider_core.catalog import build_default_provider_catalog
from provider_execution.base import ProviderSubmission
from provider_execution.registry import build_default_execution_registry
from provider_execution.service import ExecutionService
from provider_execution.service_runtime.models import ExecutionUpdate
from storage.paths import PathLayout
from storage.text_artifacts import TEXT_ARTIFACT_SPILL_BYTES


def _bootstrap_test_project(project_root: Path) -> ProjectContext:
    project_root.mkdir()
    config_dir = project_root / '.ccb'
    config_dir.mkdir(exist_ok=True)
    (config_dir / 'ccb.config').write_text('cmd; demo:fake\n', encoding='utf-8')
    return ProjectContext(
        cwd=project_root,
        project_root=project_root,
        config_dir=config_dir,
        project_id=compute_project_id(project_root),
        source='test',
    )


def _runtime(agent_name: str, *, project_id: str, layout: PathLayout, pid: int) -> AgentRuntime:
    return AgentRuntime(
        agent_name=agent_name,
        state=AgentState.IDLE,
        pid=pid,
        started_at='2026-03-30T00:00:00Z',
        last_seen_at='2026-03-30T00:00:00Z',
        runtime_ref=f'{agent_name}-runtime',
        session_ref=f'{agent_name}-session',
        workspace_path=str(layout.workspace_path(agent_name)),
        project_id=project_id,
        backend_type='tmux',
        queue_depth=0,
        socket_path=None,
        health='healthy',
    )


def _decision(*, status: CompletionStatus = CompletionStatus.COMPLETED, reply: str = 'done') -> CompletionDecision:
    return CompletionDecision(
        terminal=True,
        status=status,
        reason='task_complete' if status is CompletionStatus.COMPLETED else status.value,
        confidence=CompletionConfidence.EXACT,
        reply=reply,
        anchor_seen=True,
        reply_started=True,
        reply_stable=True,
        provider_turn_ref='turn-1',
        source_cursor=None,
        finished_at='2026-03-30T00:00:10Z',
        diagnostics={},
    )


def _failed_decision(*, reason: str = 'api_error', diagnostics: dict[str, object] | None = None) -> CompletionDecision:
    payload = dict(diagnostics or {})
    if reason == 'api_error' and 'error_type' not in payload:
        payload['error_type'] = 'provider_api_error'
    return CompletionDecision(
        terminal=True,
        status=CompletionStatus.FAILED,
        reason=reason,
        confidence=CompletionConfidence.OBSERVED,
        reply='',
        anchor_seen=True,
        reply_started=False,
        reply_stable=False,
        provider_turn_ref='turn-failed',
        source_cursor=None,
        finished_at='2026-03-30T00:00:10Z',
        diagnostics=payload,
    )


def _empty_provider_reply_decision() -> CompletionDecision:
    return CompletionDecision(
        terminal=True,
        status=CompletionStatus.INCOMPLETE,
        reason='task_complete_empty_reply',
        confidence=CompletionConfidence.DEGRADED,
        reply='',
        anchor_seen=True,
        reply_started=False,
        reply_stable=False,
        provider_turn_ref='turn-empty-provider-reply',
        source_cursor=None,
        finished_at='2026-03-30T00:00:10Z',
        diagnostics={'empty_reply': True, 'error_type': 'empty_provider_reply'},
    )


def _retryable_delivery_incomplete_decision() -> CompletionDecision:
    return CompletionDecision(
        terminal=True,
        status=CompletionStatus.INCOMPLETE,
        reason='codex_session_file_missing',
        confidence=CompletionConfidence.DEGRADED,
        reply='',
        anchor_seen=False,
        reply_started=False,
        reply_stable=False,
        provider_turn_ref='turn-delivery-missing-session',
        source_cursor=None,
        finished_at='2026-03-30T00:00:10Z',
        diagnostics={
            'delivery_failure_kind': 'delivery_session_missing',
            'delivery_retryable': True,
        },
    )


class ActiveReplyDeliveryExecutionService:
    def __init__(self) -> None:
        self.started: list[str] = []
        self.finished: list[str] = []
        self._state_store = None
        self._active: dict[str, ProviderSubmission] = {}

    def start(self, job, *, runtime_context=None):
        del runtime_context
        self.started.append(job.job_id)
        submission = ProviderSubmission(
            job_id=job.job_id,
            agent_name=job.agent_name,
            provider=job.provider,
            accepted_at='2026-03-30T00:00:00Z',
            ready_at='2026-03-30T00:00:00Z',
            source_kind=CompletionSourceKind.SESSION_EVENT_LOG,
            reply='',
            diagnostics={'provider': job.provider, 'mode': 'active'},
            runtime_state={'mode': 'active', 'request_anchor': job.job_id},
        )
        self._active[job.job_id] = submission
        return submission

    def cancel(self, job_id: str) -> None:
        self._active.pop(job_id, None)

    def finish(self, job_id: str) -> None:
        self.finished.append(job_id)
        self._active.pop(job_id, None)

    def poll(self):
        return ()


class DeferredReplyDeliveryExecutionService:
    def __init__(self) -> None:
        self.started: list[str] = []
        self.finished: list[str] = []
        self._state_store = None
        self._active: dict[str, ProviderSubmission] = {}
        self._pending_replays: dict[str, tuple] = {}

    def start(self, job, *, runtime_context=None):
        del runtime_context
        self.started.append(job.job_id)
        submission = ProviderSubmission(
            job_id=job.job_id,
            agent_name=job.agent_name,
            provider=job.provider,
            accepted_at='2026-03-30T00:00:00Z',
            ready_at='2026-03-30T00:00:00Z',
            source_kind=CompletionSourceKind.SESSION_EVENT_LOG,
            reply='',
            diagnostics={'provider': job.provider, 'mode': 'active'},
            runtime_state={
                'mode': 'active',
                'request_anchor': job.job_id,
                'reply_delivery_complete_on_dispatch': True,
                'prompt_sent': False,
            },
        )
        self._active[job.job_id] = submission
        return submission

    def cancel(self, job_id: str) -> None:
        self._active.pop(job_id, None)

    def finish(self, job_id: str) -> None:
        self.finished.append(job_id)
        self._active.pop(job_id, None)

    def poll(self):
        return ()


def _provider_config(*providers: str) -> ProjectConfig:
    agents: dict[str, AgentSpec] = {}
    for provider in providers:
        agents[provider] = AgentSpec(
            name=provider,
            provider=provider,
            target='.',
            workspace_mode=WorkspaceMode.GIT_WORKTREE,
            workspace_root=None,
            runtime_mode=RuntimeMode.PANE_BACKED,
            restore_default=RestoreMode.AUTO,
            permission_default=PermissionMode.MANUAL,
            queue_policy=QueuePolicy.SERIAL_PER_AGENT,
        )
    return ProjectConfig(version=2, default_agents=tuple(providers), agents=agents, cmd_enabled=True)


def test_dispatcher_mirrors_single_job_into_message_bureau_records(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-bureau'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    base_config = _provider_config('codex', 'claude', 'gemini')
    config = ProjectConfig(
        version=base_config.version,
        default_agents=base_config.default_agents,
        agents={
            **base_config.agents,
            'gemini': AgentSpec(
                name='gemini',
                provider='gemini',
                target='.',
                workspace_mode=WorkspaceMode.GIT_WORKTREE,
                workspace_root=None,
                runtime_mode=RuntimeMode.PANE_BACKED,
                restore_default=RestoreMode.AUTO,
                permission_default=PermissionMode.MANUAL,
                queue_policy=QueuePolicy.SERIAL_PER_AGENT,
            ),
        },
        cmd_enabled=base_config.cmd_enabled,
    )
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='hello',
            task_id='task-1',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    job_id = receipt.jobs[0].job_id
    dispatcher.tick()
    dispatcher.complete(job_id, _decision())

    message_store = MessageStore(layout)
    attempt_store = AttemptStore(layout)
    reply_store = ReplyStore(layout)
    inbox_store = InboundEventStore(layout)
    mailbox_store = MailboxStore(layout)

    message = message_store.list_all()[-1]
    assert message.target_agents == ('codex',)
    assert message.message_state is MessageState.COMPLETED

    attempt = attempt_store.get_latest_by_job_id(job_id)
    assert attempt is not None
    assert attempt.attempt_state is AttemptState.COMPLETED

    replies = reply_store.list_message(message.message_id)
    assert len(replies) == 1
    assert replies[0].terminal_status is ReplyTerminalStatus.COMPLETED
    assert replies[0].reply == 'done'

    inbound = inbox_store.get_latest_for_attempt('codex', attempt.attempt_id)
    assert inbound is not None
    assert inbound.event_type is InboundEventType.TASK_REQUEST
    assert inbound.status is InboundEventStatus.CONSUMED

    mailbox = mailbox_store.load('codex')
    assert mailbox is not None
    assert mailbox.mailbox_state is MailboxState.IDLE
    assert mailbox.queue_depth == 0
    assert mailbox.pending_reply_count == 0


def test_dispatcher_rejects_large_request_without_body_artifact(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-large-request-reject'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    with pytest.raises(DispatchError, match='exceeds 4 KiB'):
        dispatcher.submit(
            MessageEnvelope(
                project_id=ctx.project_id,
                to_agent='codex',
                from_actor='user',
                body='x' * (TEXT_ARTIFACT_SPILL_BYTES + 1),
                task_id='task-large',
                reply_to=None,
                message_type='ask',
                delivery_scope=DeliveryScope.SINGLE,
            )
        )

    assert MessageStore(layout).list_all() == []


def test_dispatcher_rejects_large_request_stub_even_with_body_artifact(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-large-stub-reject'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')
    artifact_path = layout.ccbd_text_artifacts_dir / 'ask-request' / 'body.txt'
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    artifact_text = 'full body'
    artifact_path.write_text(artifact_text, encoding='utf-8')

    import hashlib

    with pytest.raises(DispatchError, match='body stub exceeds 4 KiB'):
        dispatcher.submit(
            MessageEnvelope(
                project_id=ctx.project_id,
                to_agent='codex',
                from_actor='user',
                body='x' * (TEXT_ARTIFACT_SPILL_BYTES + 1),
                body_artifact={
                    'path': str(artifact_path),
                    'bytes': len(artifact_text.encode('utf-8')),
                    'sha256': hashlib.sha256(artifact_text.encode('utf-8')).hexdigest(),
                },
                task_id='task-large-stub',
                reply_to=None,
                message_type='ask',
                delivery_scope=DeliveryScope.SINGLE,
            )
        )

    assert MessageStore(layout).list_all() == []


def test_dispatcher_spills_large_completion_reply_before_terminal_persistence(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-large-reply-spill'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='produce long evidence',
            task_id='task-large-reply',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()
    long_reply = 'result-start\n' + ('r' * 5000) + '\nresult-end'
    dispatcher.complete(job_id, _decision(reply=long_reply))

    job = dispatcher.get(job_id)
    assert job is not None
    terminal = dict(job.terminal_decision or {})
    assert len(str(terminal['reply']).encode('utf-8')) <= 4096
    artifact = dict(terminal['diagnostics']['reply_artifact'])
    artifact_path = Path(str(artifact['path']))
    assert artifact_path.exists()
    assert artifact_path.read_text(encoding='utf-8') == long_reply

    message = MessageStore(layout).list_all()[-1]
    reply = ReplyStore(layout).list_message(message.message_id)[-1]
    assert reply.reply_artifact == artifact
    assert reply.reply == terminal['reply']


def test_dispatcher_forces_short_completion_reply_artifact(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-forced-reply-artifact'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='produce short evidence',
            task_id='task-forced-reply-artifact',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'artifact_reply': True},
        )
    ).jobs[0].job_id
    dispatcher.tick()
    dispatcher.complete(job_id, _decision(reply='short result'))

    job = dispatcher.get(job_id)
    assert job is not None
    terminal = dict(job.terminal_decision or {})
    reply_body = str(terminal['reply'])
    assert 'stored as an artifact by --artifact-reply' in reply_body
    assert 'Preview:' not in reply_body
    assert 'short result' not in reply_body
    artifact = dict(terminal['diagnostics']['reply_artifact'])
    assert terminal['diagnostics']['artifact_reply_forced'] is True
    artifact_path = Path(str(artifact['path']))
    assert artifact_path.exists()
    assert artifact_path.read_text(encoding='utf-8') == 'short result'

    message = MessageStore(layout).list_all()[-1]
    reply = ReplyStore(layout).list_message(message.message_id)[-1]
    assert reply.reply_artifact == artifact
    assert reply.reply == reply_body


def test_dispatcher_forced_artifact_reports_kimi_no_captured_reply(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-kimi-empty-reply-artifact'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('kimi', 'codex')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('kimi', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='kimi',
            from_actor='codex',
            body='produce receipt',
            task_id='task-kimi-empty-reply-artifact',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'artifact_reply': True},
        )
    ).jobs[0].job_id
    dispatcher.tick()
    dispatcher.complete(
        job_id,
        _failed_decision(
            reason='kimi_native_turn_timeout',
            diagnostics={
                'reply_chars': 0,
                'no_captured_reply': True,
                'provider_no_reply': True,
                'receipt_valid': False,
                'receipt_class': 'no_captured_reply',
            },
        ),
    )

    job = dispatcher.get(job_id)
    assert job is not None
    terminal = dict(job.terminal_decision or {})
    reply_body = str(terminal['reply'])
    assert 'no captured Kimi provider reply' in reply_body
    assert 'empty artifact for transport metadata only' in reply_body
    assert 'Instruction: no provider reply was captured' in reply_body
    assert 'Instruction: read the full text file above before acting.' not in reply_body
    artifact = dict(terminal['diagnostics']['reply_artifact'])
    assert terminal['diagnostics']['artifact_reply_forced'] is True
    assert terminal['diagnostics']['artifact_instruction'] == 'no_provider_reply_captured'
    assert terminal['diagnostics']['artifact_empty_no_provider_reply'] is True
    artifact_path = Path(str(artifact['path']))
    assert artifact_path.exists()
    assert artifact_path.read_text(encoding='utf-8') == ''
    assert artifact['bytes'] == 0

    message = MessageStore(layout).list_all()[-1]
    reply = ReplyStore(layout).list_message(message.message_id)[-1]
    assert reply.reply_artifact == artifact
    assert reply.reply == reply_body


def test_dispatcher_routes_reply_into_registered_caller_mailbox(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-registered-caller'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='Claude',
            body='hello',
            task_id='task-2',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    job_id = receipt.jobs[0].job_id
    dispatcher.tick()
    dispatcher.complete(job_id, _decision(reply='done from codex'))

    message = MessageStore(layout).list_all()[-1]
    replies = ReplyStore(layout).list_message(message.message_id)
    assert len(replies) == 1
    assert replies[0].agent_name == 'codex'

    inbox_store = InboundEventStore(layout)
    claude_events = inbox_store.list_agent('claude')
    assert len(claude_events) == 1
    assert claude_events[0].event_type is InboundEventType.TASK_REPLY
    assert claude_events[0].status is InboundEventStatus.QUEUED

    mailbox = MailboxStore(layout).load('claude')
    assert mailbox is not None
    assert mailbox.mailbox_state is MailboxState.BLOCKED
    assert mailbox.queue_depth == 1
    assert mailbox.pending_reply_count == 1
    queue_summary = dispatcher.queue('claude')
    assert queue_summary['target'] == 'claude'
    assert queue_summary['agent']['queue_depth'] == 1
    assert queue_summary['agent']['pending_reply_count'] == 1
    assert 'queued_events' not in queue_summary['agent']


def test_omp_python_ask_routes_artifact_reply_back_to_frontdesk(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agents.config_loader import load_project_config
    from cli.context import CliContextBuilder
    from cli.models import ParsedAskCommand
    from cli.services import ask as ask_service

    project_root = tmp_path / 'omp-python-return'
    _bootstrap_test_project(project_root)
    (project_root / '.ccb' / 'ccb.config').write_text(
        'frontdesk:omp, executor:omp\n', encoding='utf-8',
    )
    command = ParsedAskCommand(
        project=None, target='executor', sender=None, message='review', artifact_reply=True,
    )
    context = CliContextBuilder().build(command, cwd=project_root)
    layout = context.paths
    config = load_project_config(project_root).config
    registry = AgentRegistry(layout, config)
    for pid, name in enumerate(('frontdesk', 'executor'), start=101):
        registry.upsert(_runtime(name, project_id=context.project.project_id, layout=layout, pid=pid))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-10-22T00:00:00Z')
    monkeypatch.setenv('PI_CODING_AGENT_DIR', str(
        layout.agent_provider_state_dir('frontdesk', 'omp') / 'home' / '.omp' / 'agent'
    ))

    class Client:
        def submit(self, envelope):
            return dispatcher.submit(envelope).to_record()

    monkeypatch.setattr(
        ask_service, 'invoke_mounted_daemon',
        lambda context, allow_restart_stale, request_fn: request_fn(Client()),
    )
    summary = ask_service.submit_ask(context, command)
    job_id = summary.jobs[0]['job_id']
    dispatcher.tick()
    dispatcher.complete(job_id, _decision(reply='request_changes: review evidence'))

    attempt = AttemptStore(layout).get_latest_by_job_id(job_id)
    message = MessageStore(layout).get_latest(attempt.message_id)
    assert message.from_actor == 'frontdesk'
    reply = ReplyStore(layout).list_message(message.message_id)[0]
    assert reply.reply_artifact is not None
    assert Path(reply.reply_artifact['path']).read_text(encoding='utf-8') == 'request_changes: review evidence'
    events = InboundEventStore(layout).list_agent('frontdesk')
    assert len(events) == 1
    assert events[0].event_type is InboundEventType.TASK_REPLY
    assert events[0].status is InboundEventStatus.QUEUED
    assert MailboxStore(layout).load('frontdesk').pending_reply_count == 1


def test_dispatcher_records_empty_cancel_as_consumed_completion_notice(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-empty-cancel-notice'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='cancel without output',
            task_id='task-empty-cancel',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    job_id = receipt.jobs[0].job_id
    dispatcher.tick()

    dispatcher.cancel(job_id)
    dispatcher.cancel(job_id)

    attempt = AttemptStore(layout).get_latest_by_job_id(job_id)
    assert attempt is not None
    assert attempt.attempt_state is AttemptState.CANCELLED
    replies = ReplyStore(layout).list_message(attempt.message_id)
    assert len(replies) == 1
    assert replies[0].terminal_status is ReplyTerminalStatus.CANCELLED
    assert replies[0].reply == ''
    assert replies[0].diagnostics['notice'] is True
    assert replies[0].diagnostics['notice_kind'] == 'cancelled'
    assert replies[0].diagnostics['delivery_mode'] == 'auto_consumed_control_notice'

    caller_events = InboundEventStore(layout).list_agent('claude')
    assert len(caller_events) == 1
    assert caller_events[0].event_type is InboundEventType.COMPLETION_NOTICE
    assert caller_events[0].status is InboundEventStatus.CONSUMED
    assert caller_events[0].started_at == '2026-03-30T00:00:00Z'
    assert caller_events[0].finished_at == '2026-03-30T00:00:00Z'
    assert MailboxStore(layout).load('claude') is None
    assert dispatcher.queue('claude')['agent']['queue_depth'] == 0

    trace = dispatcher.trace(job_id)
    assert any(event['event_type'] == 'completion_notice' for event in trace['events'])
    assert trace['replies'][0]['notice'] is True
    assert trace['replies'][0]['notice_kind'] == 'cancelled'


def test_dispatcher_delivers_cancelled_reply_when_partial_output_exists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_root = tmp_path / 'repo-partial-cancel-reply'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='cancel after partial output',
            task_id='task-partial-cancel',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()
    snapshot = SimpleNamespace(
        state=SimpleNamespace(
            anchor_seen=True,
            reply_started=True,
            reply_stable=False,
            provider_turn_ref='turn-partial',
            latest_cursor=None,
        ),
        latest_decision=_decision(status=CompletionStatus.CANCELLED, reply='partial before cancellation'),
    )
    monkeypatch.setattr(dispatcher._snapshot_writer, 'load', lambda _job_id: snapshot)

    dispatcher.cancel(job_id)

    attempt = AttemptStore(layout).get_latest_by_job_id(job_id)
    assert attempt is not None
    replies = ReplyStore(layout).list_message(attempt.message_id)
    assert len(replies) == 1
    assert replies[0].terminal_status is ReplyTerminalStatus.CANCELLED
    assert replies[0].reply == 'partial before cancellation'
    assert replies[0].diagnostics.get('notice') is not True
    caller_events = InboundEventStore(layout).list_agent('claude')
    assert len(caller_events) == 1
    assert caller_events[0].event_type is InboundEventType.TASK_REPLY
    assert caller_events[0].status is InboundEventStatus.QUEUED
    mailbox = MailboxStore(layout).load('claude')
    assert mailbox is not None
    assert mailbox.queue_depth == 1
    assert mailbox.pending_reply_count == 1


def test_dispatcher_salvages_exact_provider_reply_before_cancellation(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / 'repo-cancel-hook-salvage'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('claude', 'codex')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:20Z')

    job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='cancel after Claude already finished',
            task_id='task-cancel-hook-salvage',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'artifact_reply': True},
        )
    ).jobs[0].job_id
    dispatcher.tick()

    captured = replace(
        _decision(reply='full reply from exact Stop hook'),
        diagnostics={
            'completion_source': 'hook_artifact',
            'hook_event_name': 'Stop',
            'cancel_reply_salvaged': True,
            'cancel_reply_source': 'exact_hook_artifact',
        },
    )
    cancelled: list[str] = []

    class CapturingExecution:
        def capture_cancel_evidence(self, current_job_id: str):
            assert current_job_id == job_id
            return captured

        def cancel(self, current_job_id: str) -> None:
            cancelled.append(current_job_id)

    dispatcher._execution_service = CapturingExecution()

    dispatcher.cancel(job_id)

    terminal_job = dispatcher.get(job_id)
    assert terminal_job is not None
    assert terminal_job.status is JobStatus.CANCELLED
    terminal = dict(terminal_job.terminal_decision or {})
    diagnostics = dict(terminal['diagnostics'])
    assert diagnostics['cancel_reply_salvaged'] is True
    assert diagnostics['cancel_reply_source'] == 'exact_hook_artifact'
    assert diagnostics['captured_completion_status'] == 'completed'
    assert diagnostics['hook_event_name'] == 'Stop'
    artifact = dict(diagnostics['reply_artifact'])
    artifact_path = Path(str(artifact['path']))
    assert artifact_path.read_text(encoding='utf-8') == 'full reply from exact Stop hook'
    assert artifact['bytes'] > 0
    assert cancelled == [job_id]


def test_dispatcher_labels_forced_empty_cancel_artifact_as_no_captured_reply(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / 'repo-cancel-empty-artifact'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('claude', 'codex')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:20Z')

    job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='cancel without captured output',
            task_id='task-cancel-empty-artifact',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'artifact_reply': True},
        )
    ).jobs[0].job_id
    dispatcher.tick()

    dispatcher.cancel(job_id)

    terminal_job = dispatcher.get(job_id)
    assert terminal_job is not None
    terminal = dict(terminal_job.terminal_decision or {})
    diagnostics = dict(terminal['diagnostics'])
    assert diagnostics['artifact_empty_no_provider_reply'] is True
    assert diagnostics['artifact_instruction'] == 'no_provider_reply_captured'
    assert diagnostics['no_captured_reply'] is True
    assert 'no captured claude provider reply' in str(terminal['reply'])
    artifact = dict(diagnostics['reply_artifact'])
    assert artifact['bytes'] == 0


def test_dispatcher_cancelled_chain_child_submits_one_parent_continuation_without_restart(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / 'repo-cancelled-chain-child'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    parent_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='root task',
            task_id='task-cancelled-chain-child',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()
    child_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='child task',
            task_id='task-cancelled-chain-child',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id
    edge = CallbackEdgeStore(layout).get_latest_for_child_job(child_job_id)
    assert edge is not None
    dispatcher.complete(parent_job_id, _decision(reply='delegated'))
    dispatcher.tick()

    dispatcher.cancel(child_job_id)
    dispatcher.cancel(child_job_id)

    edge = CallbackEdgeStore(layout).get_latest(edge.edge_id)
    assert edge is not None
    assert edge.state is CallbackEdgeState.CONTINUATION_SUBMITTED
    assert edge.child_status == 'cancelled'
    assert edge.continuation_job_id
    replies = ReplyStore(layout).list_message(edge.child_message_id)
    assert len(replies) == 1
    continuation = dispatcher.get(edge.continuation_job_id)
    assert continuation is not None
    assert 'Child status: cancelled' in continuation.request.body
    assert 'Child result:\n(no reply body)' in continuation.request.body
    assert MessageStore(layout).get_latest(edge.parent_message_id).message_state is MessageState.QUEUED

    restarted = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:01Z')
    restarted.tick()
    persisted = CallbackEdgeStore(layout).get_latest(edge.edge_id)
    assert persisted is not None
    assert persisted.continuation_job_id == edge.continuation_job_id
    continuation_jobs = [
        job
        for job in restarted._job_store.list_agent('codex')
        if job.request.message_type == 'chain_continuation'
    ]
    assert {job.job_id for job in continuation_jobs} == {edge.continuation_job_id}

    restarted.complete(edge.continuation_job_id, _decision(reply='final after child cancellation'))
    final_edge = CallbackEdgeStore(layout).get_latest(edge.edge_id)
    assert final_edge is not None
    assert final_edge.state is CallbackEdgeState.DONE
    assert restarted.watch(parent_job_id, start_line=0)['reply'] == 'final after child cancellation'


@pytest.mark.parametrize('persist_submitted_edge', [False, True])
def test_dispatcher_restart_repairs_continuation_interrupted_before_mailbox_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    persist_submitted_edge: bool,
) -> None:
    project_root = tmp_path / 'repo-chain-continuation-mailbox-repair'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    parent_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='root task',
            task_id='task-chain-continuation-mailbox-repair',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()
    child_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='child task',
            task_id='task-chain-continuation-mailbox-repair',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id
    edge = CallbackEdgeStore(layout).get_latest_for_child_job(child_job_id)
    assert edge is not None

    def crash_before_mailbox_record(*_args, **_kwargs):
        raise SystemExit('simulated daemon stop')

    monkeypatch.setattr(dispatcher._message_bureau, 'record_retry_attempt', crash_before_mailbox_record)
    with pytest.raises(SystemExit, match='simulated daemon stop'):
        dispatcher.complete(child_job_id, _decision(reply='child complete'))

    partial_edge = CallbackEdgeStore(layout).get_latest(edge.edge_id)
    assert partial_edge is not None
    assert partial_edge.state is CallbackEdgeState.CHILD_COMPLETED
    continuation_jobs = [
        job
        for job in dispatcher._job_store.list_agent('codex')
        if job.request.message_type == 'chain_continuation'
    ]
    assert len(continuation_jobs) == 1
    continuation_job_id = continuation_jobs[0].job_id
    assert continuation_jobs[0].status is JobStatus.QUEUED
    assert AttemptStore(layout).get_latest_by_job_id(continuation_job_id) is None
    if persist_submitted_edge:
        CallbackEdgeStore(layout).append(
            replace(
                partial_edge,
                state=CallbackEdgeState.CONTINUATION_SUBMITTED,
                continuation_job_id=continuation_job_id,
                continuation_message_id=partial_edge.parent_message_id,
            )
        )

    restarted = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:01Z')
    assert restarted.tick() == ()
    repaired_edge = CallbackEdgeStore(layout).get_latest(edge.edge_id)
    assert repaired_edge is not None
    assert repaired_edge.state is CallbackEdgeState.CONTINUATION_SUBMITTED
    assert repaired_edge.continuation_job_id == continuation_job_id
    repaired_attempt = AttemptStore(layout).get_latest_by_job_id(continuation_job_id)
    assert repaired_attempt is not None
    repaired_inbound = InboundEventStore(layout).get_latest_for_attempt(
        'codex',
        repaired_attempt.attempt_id,
    )
    assert repaired_inbound is not None
    assert repaired_inbound.status is InboundEventStatus.QUEUED

    restarted.complete(parent_job_id, _decision(reply='delegated'))
    started = restarted.tick()
    assert [job.job_id for job in started] == [continuation_job_id]
    assert len(
        {
            attempt.attempt_id
            for attempt in AttemptStore(layout).list_message(repaired_edge.parent_message_id)
            if attempt.job_id == continuation_job_id
        }
    ) == 1
    restarted.complete(continuation_job_id, _decision(reply='final after restart repair'))
    assert restarted.watch(parent_job_id, start_line=0)['reply'] == 'final after restart repair'


def test_dispatcher_callback_repair_does_not_rescan_historical_continuations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_root = tmp_path / 'repo-callback-repair-bounded-history'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    callback_store = CallbackEdgeStore(layout)
    bureau = MessageBureauFacade(
        layout,
        config=config,
        clock=lambda: '2026-03-30T00:00:00Z',
        callback_edge_store=callback_store,
    )
    dispatcher = JobDispatcher(
        layout,
        config,
        registry,
        message_bureau=bureau,
        clock=lambda: '2026-03-30T00:00:00Z',
    )

    for index in range(300):
        callback_store.append(
            CallbackEdgeRecord(
                edge_id=f'cb-history-{index}',
                parent_job_id=f'job-parent-{index}',
                parent_message_id=f'msg-parent-{index}',
                parent_agent='codex',
                child_job_id=f'job-child-{index}',
                child_message_id=f'msg-child-{index}',
                callback_target_agent='codex',
                original_caller='user',
                original_task_id=f'task-{index}',
                state=CallbackEdgeState.CONTINUATION_SUBMITTED,
                continuation_job_id=f'job-continuation-{index}',
                continuation_message_id=f'msg-parent-{index}',
                created_at='2026-03-30T00:00:00Z',
                updated_at='2026-03-30T00:00:01Z',
            )
        )

    list_all_calls = 0
    job_history_scans = 0
    original_list_all = callback_store.list_all
    original_list_agent = dispatcher._job_store.list_agent

    def counted_list_all():
        nonlocal list_all_calls
        list_all_calls += 1
        return original_list_all()

    def counted_list_agent(agent_name: str):
        nonlocal job_history_scans
        job_history_scans += 1
        return original_list_agent(agent_name)

    monkeypatch.setattr(callback_store, 'list_all', counted_list_all)
    monkeypatch.setattr(dispatcher._job_store, 'list_agent', counted_list_agent)

    assert bureau.pending_callback_edges() == ()
    assert dispatcher.tick() == ()
    assert dispatcher.tick() == ()
    assert list_all_calls == 1
    assert job_history_scans == 0


def test_dispatcher_callback_repair_skips_pending_edges_with_outstanding_children(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_root = tmp_path / 'repo-callback-repair-pending-outstanding'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    callback_store = CallbackEdgeStore(layout)
    bureau = MessageBureauFacade(
        layout,
        config=config,
        clock=lambda: '2026-03-30T00:00:00Z',
        callback_edge_store=callback_store,
    )
    dispatcher = JobDispatcher(
        layout,
        config,
        registry,
        message_bureau=bureau,
        clock=lambda: '2026-03-30T00:00:00Z',
    )

    for index in range(300):
        child_job_id = f'job-child-pending-{index}'
        callback_store.append(
            CallbackEdgeRecord(
                edge_id=f'cb-pending-{index}',
                parent_job_id=f'job-parent-{index}',
                parent_message_id=f'msg-parent-{index}',
                parent_agent='codex',
                child_job_id=child_job_id,
                child_message_id=f'msg-child-{index}',
                callback_target_agent='codex',
                original_caller='user',
                original_task_id=f'task-{index}',
                state=CallbackEdgeState.PENDING,
                created_at='2026-03-30T00:00:00Z',
                updated_at='2026-03-30T00:00:01Z',
            )
        )
        dispatcher._state.remember_job(child_job_id, TargetKind.AGENT, 'codex')
        dispatcher._state.enqueue_for(TargetKind.AGENT, 'codex', child_job_id)

    job_history_scans = 0
    original_list_agent = dispatcher._job_store.list_agent

    def counted_list_agent(agent_name: str):
        nonlocal job_history_scans
        job_history_scans += 1
        return original_list_agent(agent_name)

    monkeypatch.setattr(dispatcher._job_store, 'list_agent', counted_list_agent)

    assert len(bureau.pending_callback_edges()) == 300
    assert repair_callback_edges(dispatcher) == ()
    assert job_history_scans == 0


def test_dispatcher_empty_cancel_preserves_preexisting_caller_mailbox_head(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-cancel-preexisting-mailbox'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    for body in ('existing active', 'existing queued'):
        dispatcher.submit(
            MessageEnvelope(
                project_id=ctx.project_id,
                to_agent='claude',
                from_actor='user',
                body=body,
                task_id='task-existing-mailbox',
                reply_to=None,
                message_type='ask',
                delivery_scope=DeliveryScope.SINGLE,
            )
        )
    cancelled_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='cancel me',
            task_id='task-cancel-preexisting',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()
    before_queue = dispatcher.queue('claude')['agent']
    before_head = dispatcher.inbox('claude')['head']['inbound_event_id']

    dispatcher.cancel(cancelled_job_id)

    after_queue = dispatcher.queue('claude')['agent']
    assert after_queue['queue_depth'] == before_queue['queue_depth']
    assert after_queue['pending_reply_count'] == before_queue['pending_reply_count']
    assert dispatcher.inbox('claude')['head']['inbound_event_id'] == before_head


def test_dispatcher_completion_wins_cancel_race_without_terminal_overwrite(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-complete-cancel-race'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')
    job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='race terminalization',
            task_id='task-complete-cancel-race',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()

    cancel_entered = threading.Event()
    release_cancel = threading.Event()

    class BlockingCancelExecution:
        def cancel(self, _job_id: str) -> None:
            cancel_entered.set()
            assert release_cancel.wait(timeout=2)

        def finish(self, _job_id: str) -> None:
            return None

    dispatcher._execution_service = BlockingCancelExecution()
    cancel_errors: list[BaseException] = []

    def cancel_job() -> None:
        try:
            dispatcher.cancel(job_id)
        except BaseException as exc:
            cancel_errors.append(exc)

    cancel_thread = threading.Thread(target=cancel_job)
    cancel_thread.start()
    assert cancel_entered.wait(timeout=2)
    dispatcher.complete(job_id, _decision(reply='completion won'))
    release_cancel.set()
    cancel_thread.join(timeout=2)

    assert not cancel_thread.is_alive()
    assert len(cancel_errors) == 1
    assert 'job is already terminal: completed' in str(cancel_errors[0])
    terminal = dispatcher.get(job_id)
    assert terminal is not None
    assert terminal.status is JobStatus.COMPLETED
    attempt = AttemptStore(layout).get_latest_by_job_id(job_id)
    assert attempt is not None
    assert attempt.attempt_state is AttemptState.COMPLETED
    replies = ReplyStore(layout).list_message(attempt.message_id)
    assert len(replies) == 1
    assert replies[0].terminal_status is ReplyTerminalStatus.COMPLETED
    assert replies[0].reply == 'completion won'
    snapshot = dispatcher.get_snapshot(job_id)
    assert snapshot is not None
    assert snapshot.latest_decision.status is CompletionStatus.COMPLETED
    assert snapshot.latest_decision.reply == 'completion won'
    assert not cancel_flag_path(layout, 'codex', job_id).exists()


def test_dispatcher_callback_retry_owns_result_after_silent_recovery_cancel(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-callback-silent-recovery-cancel'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    parent_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='root task',
            task_id='task-silent-recovery-cancel',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()
    child_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='child task',
            task_id='task-silent-recovery-cancel',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id
    edge = CallbackEdgeStore(layout).get_latest_for_child_job(child_job_id)
    assert edge is not None
    dispatcher.complete(parent_job_id, _decision(reply='delegated'))
    dispatcher.tick()

    dispatcher.cancel(child_job_id, record_reply=False)

    cancelled_edge = CallbackEdgeStore(layout).get_latest(edge.edge_id)
    assert cancelled_edge is not None
    assert cancelled_edge.state is CallbackEdgeState.PENDING
    assert ReplyStore(layout).list_message(edge.child_message_id) == []
    retry = dispatcher.retry(child_job_id)
    dispatcher.tick()
    dispatcher.complete(retry['job_id'], _decision(reply='recovered child result'))

    completed_edge = CallbackEdgeStore(layout).get_latest(edge.edge_id)
    assert completed_edge is not None
    assert completed_edge.state is CallbackEdgeState.CONTINUATION_SUBMITTED
    assert completed_edge.child_status == 'completed'
    assert completed_edge.continuation_job_id
    replies = ReplyStore(layout).list_message(edge.child_message_id)
    assert len(replies) == 1
    assert replies[0].reply == 'recovered child result'
    continuation = dispatcher.get(completed_edge.continuation_job_id)
    assert continuation is not None
    assert 'Child status: completed' in continuation.request.body
    assert 'recovered child result' in continuation.request.body


def test_dispatcher_cancelled_chain_parent_terminalizes_outgoing_edge(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-cancelled-chain-parent'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    parent_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='root task',
            task_id='task-cancelled-chain-parent',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()
    child_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='child task',
            task_id='task-cancelled-chain-parent',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id
    edge = CallbackEdgeStore(layout).get_latest_for_child_job(child_job_id)
    assert edge is not None

    dispatcher.cancel(parent_job_id)

    cancelled = CallbackEdgeStore(layout).get_latest(edge.edge_id)
    assert cancelled is not None
    assert cancelled.state is CallbackEdgeState.FAILED
    assert cancelled.diagnostics['failure_reason'] == 'chain_parent_cancelled'
    assert cancelled.diagnostics['cancelled_parent_job_id'] == parent_job_id
    dispatcher.tick()
    dispatcher.complete(child_job_id, _decision(reply='late child result'))
    final_edge = CallbackEdgeStore(layout).get_latest(edge.edge_id)
    assert final_edge is not None
    assert final_edge.state is CallbackEdgeState.FAILED
    assert final_edge.continuation_job_id is None


def test_dispatcher_silence_hides_success_reply_body_for_caller_mailbox(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-silence-success'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='hello',
            task_id='task-silent',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            silence_on_success=True,
        )
    )
    job_id = receipt.jobs[0].job_id
    dispatcher.tick()
    dispatcher.complete(job_id, _decision(reply='done from codex'))

    message = MessageStore(layout).list_all()[-1]
    replies = ReplyStore(layout).list_message(message.message_id)
    assert len(replies) == 1
    assert replies[0].terminal_status is ReplyTerminalStatus.COMPLETED
    assert replies[0].reply == (
        'CCB_COMPLETE from=codex status=completed job='
        f'{job_id} task=task-silent result=hidden'
    )
    assert replies[0].diagnostics.get('silence_on_success') is True
    assert InboundEventStore(layout).list_agent('claude') == []
    assert MailboxStore(layout).load('claude') is None


def test_dispatcher_silence_does_not_hide_failure_reply_body(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-silence-failure'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='hello',
            task_id='task-silent-fail',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            silence_on_success=True,
        )
    )
    job_id = receipt.jobs[0].job_id
    dispatcher.tick()
    dispatcher.complete(
        job_id,
        replace(
            _failed_decision(
                reason='api_error',
                diagnostics={
                    'error_type': 'provider_api_error',
                    'error_code': 'unauthorized',
                    'error_message': 'login required',
                },
            ),
            reply='raw failure body',
        ),
    )

    message = MessageStore(layout).list_all()[-1]
    replies = ReplyStore(layout).list_message(message.message_id)
    assert len(replies) == 1
    assert replies[0].terminal_status is ReplyTerminalStatus.FAILED
    assert replies[0].reply
    assert 'result=hidden' not in replies[0].reply
    assert replies[0].diagnostics.get('silence_on_success') is True
    assert len(InboundEventStore(layout).list_agent('claude')) == 1


def test_dispatcher_callback_routes_child_result_as_parent_continuation(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-callback-happy'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    parent_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='review with help\n\nCCB_REPLY_MODE: compact',
            task_id='task-callback',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()

    child_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='collect evidence\n\nCCB_REPLY_MODE: silent',
            task_id='task-callback',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id
    edge = CallbackEdgeStore(layout).get_latest_for_child_job(child_job_id)
    assert edge is not None
    assert edge.parent_job_id == parent_job_id
    assert edge.diagnostics['parent_body'] == 'review with help'
    assert edge.diagnostics['child_body'] == 'collect evidence'

    dispatcher.complete(parent_job_id, _decision(reply='delegated to claude'))
    parent_job = dispatcher.get(parent_job_id)
    assert parent_job is not None
    assert parent_job.terminal_decision['delegated'] is True
    assert ReplyStore(layout).list_message(edge.parent_message_id) == []
    assert MessageStore(layout).get_latest(edge.parent_message_id).message_state is MessageState.RUNNING

    dispatcher.tick()
    dispatcher.complete(child_job_id, _decision(reply='evidence found'))

    edge = CallbackEdgeStore(layout).get_latest(edge.edge_id)
    assert edge is not None
    assert edge.state is CallbackEdgeState.CONTINUATION_SUBMITTED
    assert edge.continuation_job_id
    assert MessageStore(layout).get_latest(edge.child_message_id).message_state is MessageState.COMPLETED
    assert InboundEventStore(layout).list_agent('codex')[-1].event_type is InboundEventType.TASK_REQUEST

    dispatcher.tick()
    continuation_job = dispatcher.get(edge.continuation_job_id)
    assert continuation_job is not None
    assert continuation_job.request.from_actor == 'user'
    assert continuation_job.request.message_type == 'chain_continuation'
    assert 'evidence found' in continuation_job.request.body
    assert 'Finish this current response with the final result.' in continuation_job.request.body
    assert 'Do not call ask, --chain, or --silence to the original caller' in continuation_job.request.body

    dispatcher.complete(edge.continuation_job_id, _decision(reply='final answer'))
    final_edge = CallbackEdgeStore(layout).get_latest(edge.edge_id)
    assert final_edge is not None
    assert final_edge.state is CallbackEdgeState.DONE
    assert MessageStore(layout).get_latest(edge.parent_message_id).message_state is MessageState.COMPLETED
    assert [reply.reply for reply in ReplyStore(layout).list_message(edge.parent_message_id)] == ['final answer']

    root_snapshot = dispatcher.watch(parent_job_id, start_line=0)
    assert root_snapshot['reply'] == 'final answer'
    assert root_snapshot['visible_reply_source'] == 'message_bureau_reply'
    assert root_snapshot['completion_reason'] == 'task_complete'


def test_dispatcher_callback_continuation_uses_artifact_for_large_child_reply(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-callback-large-child'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    parent_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='review with long evidence',
            task_id='task-callback-large',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()

    child_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='collect long evidence',
            task_id='task-callback-large',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id
    edge = CallbackEdgeStore(layout).get_latest_for_child_job(child_job_id)
    assert edge is not None
    dispatcher.complete(parent_job_id, _decision(reply='delegated'))

    dispatcher.tick()
    long_reply = 'child-start\n' + ('z' * 5000) + '\nchild-end'
    dispatcher.complete(child_job_id, _decision(reply=long_reply))

    edge = CallbackEdgeStore(layout).get_latest(edge.edge_id)
    assert edge is not None
    continuation_job = dispatcher.get(edge.continuation_job_id)
    assert continuation_job is not None
    assert len(continuation_job.request.body.encode('utf-8')) <= 4096
    assert 'Full child reply artifact:' in continuation_job.request.body
    assert 'child-end' not in continuation_job.request.body
    child_reply = ReplyStore(layout).get_latest(edge.child_reply_id)
    assert child_reply is not None
    assert child_reply.reply_artifact is not None
    assert Path(str(child_reply.reply_artifact['path'])).read_text(encoding='utf-8') == long_reply


def test_dispatcher_callback_continuation_uses_forced_artifact_for_short_child_reply(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-callback-forced-short-child'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    parent_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='review with file-backed evidence',
            task_id='task-callback-forced-artifact',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()

    child_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='collect short evidence',
            task_id='task-callback-forced-artifact',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain', 'artifact_reply': True},
        )
    ).jobs[0].job_id
    edge = CallbackEdgeStore(layout).get_latest_for_child_job(child_job_id)
    assert edge is not None
    dispatcher.complete(parent_job_id, _decision(reply='delegated'))

    dispatcher.tick()
    dispatcher.complete(child_job_id, _decision(reply='short child result'))

    edge = CallbackEdgeStore(layout).get_latest(edge.edge_id)
    assert edge is not None
    continuation_job = dispatcher.get(edge.continuation_job_id)
    assert continuation_job is not None
    assert 'Full child reply artifact:' in continuation_job.request.body
    assert 'short child result' not in continuation_job.request.body
    child_reply = ReplyStore(layout).get_latest(edge.child_reply_id)
    assert child_reply is not None
    assert child_reply.reply_artifact is not None
    assert Path(str(child_reply.reply_artifact['path'])).read_text(encoding='utf-8') == 'short child result'


def test_dispatcher_callback_rejects_without_active_parent(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-callback-no-parent'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    with pytest.raises(Exception, match='active parent job'):
        dispatcher.submit(
            MessageEnvelope(
                project_id=ctx.project_id,
                to_agent='claude',
                from_actor='codex',
                body='collect evidence',
                task_id='task-callback',
                reply_to=None,
                message_type='ask',
                delivery_scope=DeliveryScope.SINGLE,
                route_options={'mode': 'chain'},
            )
        )
    assert MessageStore(layout).list_all() == []
    assert CallbackEdgeStore(layout).list_all() == []
    assert dispatcher._job_store.list_agent('claude') == []
    assert AttemptStore(layout).list_agent('claude') == []
    assert InboundEventStore(layout).list_agent('claude') == []


@pytest.mark.parametrize('completion_path', ('direct', 'poll'))
def test_chain_submission_linearizes_parent_terminalization_before_edge_registration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    completion_path: str,
) -> None:
    from ccbd.services.dispatcher_runtime import submission_recording

    project_root = tmp_path / f'repo-callback-linearized-{completion_path}'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')
    parent_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='root task',
            task_id='task-callback-linearized',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()

    if completion_path == 'poll':
        class PollExecution:
            def __init__(self) -> None:
                self._emitted = False

            def poll(self):
                if self._emitted:
                    return ()
                self._emitted = True
                return (
                    ExecutionUpdate(
                        job_id=parent_job_id,
                        items=(),
                        decision=_decision(reply='delegated'),
                    ),
                )

            def finish(self, _job_id: str) -> None:
                pass

        dispatcher._execution_service = PollExecution()

    registration_entered = threading.Event()
    allow_registration = threading.Event()
    completion_started = threading.Event()
    completion_done = threading.Event()
    original_register = submission_recording.register_callback_edge

    def blocking_register(*args, **kwargs):
        registration_entered.set()
        assert allow_registration.wait(timeout=2)
        return original_register(*args, **kwargs)

    monkeypatch.setattr(submission_recording, 'register_callback_edge', blocking_register)
    submitted: list[object] = []
    submission_errors: list[BaseException] = []

    def submit_child() -> None:
        try:
            submitted.append(
                dispatcher.submit(
                    MessageEnvelope(
                        project_id=ctx.project_id,
                        to_agent='claude',
                        from_actor='codex',
                        body='review',
                        task_id='task-callback-linearized',
                        reply_to=None,
                        message_type='ask',
                        delivery_scope=DeliveryScope.SINGLE,
                        route_options={'mode': 'chain'},
                    )
                )
            )
        except BaseException as exc:
            submission_errors.append(exc)

    submit_thread = threading.Thread(target=submit_child)
    submit_thread.start()
    assert registration_entered.wait(timeout=2)

    def complete_parent() -> None:
        completion_started.set()
        if completion_path == 'poll':
            dispatcher.poll_completions()
        else:
            dispatcher.complete(parent_job_id, _decision(reply='delegated'))
        completion_done.set()

    complete_thread = threading.Thread(target=complete_parent)
    complete_thread.start()
    assert completion_started.wait(timeout=2)
    assert not completion_done.wait(timeout=0.1)
    allow_registration.set()
    submit_thread.join(timeout=2)
    complete_thread.join(timeout=2)

    assert not submit_thread.is_alive()
    assert not complete_thread.is_alive()
    assert submission_errors == []
    child_job_id = submitted[0].jobs[0].job_id
    child_job = dispatcher.get(child_job_id)
    assert child_job is not None
    attempt = AttemptStore(layout).get_latest_by_job_id(child_job_id)
    assert attempt is not None
    message = MessageStore(layout).get_latest(attempt.message_id)
    assert message is not None
    inbound = InboundEventStore(layout).get_latest_for_attempt('claude', attempt.attempt_id)
    assert inbound is not None
    edge = CallbackEdgeStore(layout).get_latest_for_child_job(child_job_id)
    assert edge is not None
    assert edge.parent_job_id == parent_job_id
    assert completion_done.is_set()


def test_parent_terminal_before_chain_submission_has_zero_child_side_effects(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / 'repo-callback-parent-first'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')
    parent_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='root task',
            task_id='task-callback-parent-first',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()
    dispatcher.complete(parent_job_id, _decision())
    message_count = len(MessageStore(layout).list_all())

    with pytest.raises(DispatchError, match='active parent job'):
        dispatcher.submit(
            MessageEnvelope(
                project_id=ctx.project_id,
                to_agent='claude',
                from_actor='codex',
                body='late review',
                task_id='task-callback-parent-first',
                reply_to=None,
                message_type='ask',
                delivery_scope=DeliveryScope.SINGLE,
                route_options={'mode': 'chain'},
            )
        )

    assert dispatcher._job_store.list_agent('claude') == []
    assert len(MessageStore(layout).list_all()) == message_count
    assert AttemptStore(layout).list_agent('claude') == []
    assert InboundEventStore(layout).list_agent('claude') == []
    assert CallbackEdgeStore(layout).list_all() == []


@pytest.mark.parametrize('terminalizer', ('cancel', 'terminate'))
def test_chain_submission_linearizes_cancel_and_terminate_without_locking_provider_io(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    terminalizer: str,
) -> None:
    from ccbd.services.dispatcher_runtime import submission_recording

    project_root = tmp_path / f'repo-callback-{terminalizer}'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')
    parent_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='root task',
            task_id=f'task-callback-{terminalizer}',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()

    provider_cancelled = threading.Event()

    class ExecutionSpy:
        def cancel(self, _job_id: str) -> None:
            provider_cancelled.set()

        def finish(self, _job_id: str) -> None:
            pass

    dispatcher._execution_service = ExecutionSpy()
    registration_entered = threading.Event()
    allow_registration = threading.Event()
    original_register = submission_recording.register_callback_edge

    def blocking_register(*args, **kwargs):
        registration_entered.set()
        assert allow_registration.wait(timeout=2)
        return original_register(*args, **kwargs)

    monkeypatch.setattr(submission_recording, 'register_callback_edge', blocking_register)
    submitted: list[object] = []

    def submit_child() -> None:
        submitted.append(
            dispatcher.submit(
                MessageEnvelope(
                    project_id=ctx.project_id,
                    to_agent='claude',
                    from_actor='codex',
                    body='review',
                    task_id=f'task-callback-{terminalizer}',
                    reply_to=None,
                    message_type='ask',
                    delivery_scope=DeliveryScope.SINGLE,
                    route_options={'mode': 'chain'},
                )
            )
        )

    submit_thread = threading.Thread(target=submit_child)
    submit_thread.start()
    assert registration_entered.wait(timeout=2)
    terminal_errors: list[BaseException] = []

    def terminalize_parent() -> None:
        try:
            if terminalizer == 'cancel':
                dispatcher.cancel(parent_job_id)
            else:
                dispatcher.terminate_nonterminal_jobs(shutdown_reason='test', forced=True)
        except BaseException as exc:
            terminal_errors.append(exc)

    terminal_thread = threading.Thread(target=terminalize_parent)
    terminal_thread.start()
    assert provider_cancelled.wait(timeout=2)
    assert terminal_thread.is_alive()
    allow_registration.set()
    submit_thread.join(timeout=2)
    terminal_thread.join(timeout=2)

    assert not submit_thread.is_alive()
    assert not terminal_thread.is_alive()
    assert terminal_errors == []
    child_job_id = submitted[0].jobs[0].job_id
    edge = CallbackEdgeStore(layout).get_latest_for_child_job(child_job_id)
    assert edge is not None
    assert edge.parent_job_id == parent_job_id


def test_dispatcher_rejects_plain_nested_ask_from_active_parent(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-plain-nested-ask'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='root task',
            task_id='task-plain-nested',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    dispatcher.tick()

    with pytest.raises(DispatchError, match='plain ask from an active CCB task requires --chain'):
        dispatcher.submit(
            MessageEnvelope(
                project_id=ctx.project_id,
                to_agent='claude',
                from_actor='codex',
                body='child task',
                task_id='task-plain-nested',
                reply_to=None,
                message_type='ask',
                delivery_scope=DeliveryScope.SINGLE,
            )
        )

    assert dispatcher._job_store.list_agent('claude') == []
    assert CallbackEdgeStore(layout).list_all() == []


def test_dispatcher_allows_silent_nested_ask_from_active_parent(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-silent-nested-ask'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='root task',
            task_id='task-silent-nested',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    dispatcher.tick()

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='independent child task',
            task_id='task-silent-nested',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            silence_on_success=True,
        )
    )

    assert receipt.jobs[0].agent_name == 'claude'
    assert receipt.jobs[0].status is JobStatus.ACCEPTED
    assert CallbackEdgeStore(layout).list_all() == []


def test_dispatcher_reply_delivery_is_not_a_chain_parent(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-reply-delivery-not-chain-parent'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    execution_service = DeferredReplyDeliveryExecutionService()
    dispatcher = JobDispatcher(
        layout,
        config,
        registry,
        execution_service=execution_service,
        clock=lambda: '2026-03-30T00:00:00Z',
    )

    source_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='produce a reply for codex',
            task_id='task-reply-delivery-parent-filter',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()
    dispatcher.complete(source_job_id, _decision(reply='reply for codex'))

    started = dispatcher.tick()
    assert len(started) == 1
    delivery_job = started[0]
    assert delivery_job.agent_name == 'codex'
    assert delivery_job.request.message_type == 'reply_delivery'
    assert delivery_job.status is JobStatus.RUNNING

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='independent communication check',
            task_id='task-independent-communication',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )

    assert receipt.jobs[0].status is JobStatus.ACCEPTED
    assert CallbackEdgeStore(layout).list_all() == []

    with pytest.raises(DispatchError, match='active parent job'):
        dispatcher.submit(
            MessageEnvelope(
                project_id=ctx.project_id,
                to_agent='claude',
                from_actor='codex',
                body='do not invent a chain edge',
                task_id='task-reply-delivery-chain-reject',
                reply_to=None,
                message_type='ask',
                delivery_scope=DeliveryScope.SINGLE,
                route_options={'mode': 'chain'},
            )
        )

    assert CallbackEdgeStore(layout).list_all() == []


def test_dispatcher_rejects_callback_from_continuation_to_original_caller(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-callback-continuation-upstream-reject'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    registry.upsert(_runtime('gemini', project_id=ctx.project_id, layout=layout, pid=103))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    parent_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='parent task',
            task_id='task-continuation-upstream-reject',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()
    child_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='gemini',
            from_actor='claude',
            body='child task',
            task_id='task-continuation-upstream-reject',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id
    edge = CallbackEdgeStore(layout).get_latest_for_child_job(child_job_id)
    assert edge is not None
    assert edge.original_caller == 'codex'
    dispatcher.complete(parent_job_id, _decision(reply='delegated'))
    dispatcher.tick()
    dispatcher.complete(child_job_id, _decision(reply='child result'))

    edge = CallbackEdgeStore(layout).get_latest(edge.edge_id)
    assert edge is not None
    assert edge.continuation_job_id
    dispatcher.tick()

    with pytest.raises(DispatchError, match='result-chain continuation job .* original caller codex'):
        dispatcher.submit(
            MessageEnvelope(
                project_id=ctx.project_id,
                to_agent='codex',
                from_actor='claude',
                body='incorrect final delivery',
                task_id='task-continuation-upstream-reject',
                reply_to=None,
                message_type='ask',
                delivery_scope=DeliveryScope.SINGLE,
                route_options={'mode': 'chain'},
            )
        )

    assert dispatcher._job_store.list_agent('codex') == []
    assert not [
        current
        for current in CallbackEdgeStore(layout).list_all()
        if current.parent_job_id == edge.continuation_job_id
    ]
    assert CallbackEdgeStore(layout).get_latest(edge.edge_id).state is CallbackEdgeState.CONTINUATION_SUBMITTED


def test_dispatcher_allows_callback_from_continuation_to_different_child(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-callback-continuation-different-child'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini', 'droid')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    registry.upsert(_runtime('gemini', project_id=ctx.project_id, layout=layout, pid=103))
    registry.upsert(_runtime('droid', project_id=ctx.project_id, layout=layout, pid=104))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    parent_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='parent task',
            task_id='task-continuation-different-child',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()
    child_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='gemini',
            from_actor='claude',
            body='child task',
            task_id='task-continuation-different-child',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id
    edge = CallbackEdgeStore(layout).get_latest_for_child_job(child_job_id)
    assert edge is not None
    dispatcher.complete(parent_job_id, _decision(reply='delegated'))
    dispatcher.tick()
    dispatcher.complete(child_job_id, _decision(reply='child result'))

    edge = CallbackEdgeStore(layout).get_latest(edge.edge_id)
    assert edge is not None and edge.continuation_job_id
    dispatcher.tick()
    followup_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='droid',
            from_actor='claude',
            body='follow-up child task',
            task_id='task-continuation-different-child',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id

    followup_edge = CallbackEdgeStore(layout).get_latest_for_child_job(followup_job_id)
    assert followup_edge is not None
    assert followup_edge.parent_job_id == edge.continuation_job_id
    assert followup_edge.original_caller == 'codex'


def test_dispatcher_rejects_callback_from_continuation_with_missing_edge(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-callback-continuation-missing-edge'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'droid')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    registry.upsert(_runtime('droid', project_id=ctx.project_id, layout=layout, pid=103))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='orphan continuation',
            task_id='task-continuation-missing-edge',
            reply_to=None,
            message_type='chain_continuation',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain_continuation', 'chain_edge_id': 'cb_missing'},
        )
    )
    dispatcher.tick()

    with pytest.raises(DispatchError, match='could not resolve chain edge cb_missing'):
        dispatcher.submit(
            MessageEnvelope(
                project_id=ctx.project_id,
                to_agent='droid',
                from_actor='claude',
                body='child task',
                task_id='task-continuation-missing-edge',
                reply_to=None,
                message_type='ask',
                delivery_scope=DeliveryScope.SINGLE,
                route_options={'mode': 'chain'},
            )
        )

    assert dispatcher._job_store.list_agent('droid') == []
    assert CallbackEdgeStore(layout).list_all() == []


def test_dispatcher_callback_child_failure_still_continues_parent(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-callback-child-failure'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    parent_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='review with help',
            task_id='task-callback-fail',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()
    child_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='collect evidence',
            task_id='task-callback-fail',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id
    edge = CallbackEdgeStore(layout).get_latest_for_child_job(child_job_id)
    assert edge is not None
    dispatcher.complete(parent_job_id, _decision(reply='delegated'))
    dispatcher.tick()
    dispatcher.complete(
        child_job_id,
        _failed_decision(
            reason='api_error',
            diagnostics={
                'error_type': 'provider_api_error',
                'error_code': 'unauthorized',
                'error_message': 'login required',
            },
        ),
    )

    edge = CallbackEdgeStore(layout).get_latest(edge.edge_id)
    assert edge is not None
    assert edge.state is CallbackEdgeState.CONTINUATION_SUBMITTED
    continuation = dispatcher.get(edge.continuation_job_id)
    assert continuation is not None
    assert 'Child status: failed' in continuation.request.body


def test_dispatcher_callback_chain_waits_for_nested_child_message(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-callback-chain'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    registry.upsert(_runtime('gemini', project_id=ctx.project_id, layout=layout, pid=103))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    a_job = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='root task',
            task_id='task-chain',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()
    b_job = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='middle task',
            task_id='task-chain',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id
    edge_ab = CallbackEdgeStore(layout).get_latest_for_child_job(b_job)
    assert edge_ab is not None
    dispatcher.complete(a_job, _decision(reply='delegated to b'))
    dispatcher.tick()

    c_job = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='gemini',
            from_actor='claude',
            body='leaf task',
            task_id='task-chain',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id
    edge_bc = CallbackEdgeStore(layout).get_latest_for_child_job(c_job)
    assert edge_bc is not None
    dispatcher.complete(b_job, _decision(reply='delegated to c'))

    edge_ab = CallbackEdgeStore(layout).get_latest(edge_ab.edge_id)
    assert edge_ab is not None
    assert edge_ab.state is CallbackEdgeState.PENDING

    dispatcher.tick()
    dispatcher.complete(c_job, _decision(reply='leaf result'))
    edge_bc = CallbackEdgeStore(layout).get_latest(edge_bc.edge_id)
    assert edge_bc is not None
    assert edge_bc.continuation_job_id

    dispatcher.tick()
    dispatcher.complete(edge_bc.continuation_job_id, _decision(reply='middle final'))
    edge_bc = CallbackEdgeStore(layout).get_latest(edge_bc.edge_id)
    assert edge_bc is not None
    assert edge_bc.state is CallbackEdgeState.DONE
    edge_ab = CallbackEdgeStore(layout).get_latest(edge_ab.edge_id)
    assert edge_ab is not None
    assert edge_ab.continuation_job_id

    dispatcher.tick()
    continuation_a = dispatcher.get(edge_ab.continuation_job_id)
    assert continuation_a is not None
    assert 'middle final' in continuation_a.request.body


def test_dispatcher_allows_same_child_chain_across_multiple_continuations(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-callback-chain-same-child-multi-round'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    registry.upsert(_runtime('gemini', project_id=ctx.project_id, layout=layout, pid=103))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    b_job = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='answer after consulting gemini until ready',
            task_id='task-chain-same-child-multi-round',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()

    first_c_job = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='gemini',
            from_actor='claude',
            body='first evidence pass',
            task_id='task-chain-same-child-multi-round',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id
    first_edge = CallbackEdgeStore(layout).get_latest_for_child_job(first_c_job)
    assert first_edge is not None
    assert first_edge.parent_job_id == b_job
    dispatcher.complete(b_job, _decision(reply='delegated first pass'))
    dispatcher.tick()
    dispatcher.complete(first_c_job, _decision(reply='first evidence'))

    first_edge = CallbackEdgeStore(layout).get_latest(first_edge.edge_id)
    assert first_edge is not None
    assert first_edge.continuation_job_id
    dispatcher.tick()
    first_continuation = dispatcher.get(first_edge.continuation_job_id)
    assert first_continuation is not None
    assert first_continuation.request.message_type == 'chain_continuation'
    assert 'first evidence' in first_continuation.request.body

    second_c_job = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='gemini',
            from_actor='claude',
            body='second evidence pass',
            task_id='task-chain-same-child-multi-round',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id
    second_edge = CallbackEdgeStore(layout).get_latest_for_child_job(second_c_job)
    assert second_edge is not None
    assert second_edge.parent_job_id == first_edge.continuation_job_id
    dispatcher.complete(first_edge.continuation_job_id, _decision(reply='delegated second pass'))
    dispatcher.tick()
    dispatcher.complete(second_c_job, _decision(reply='second evidence'))

    second_edge = CallbackEdgeStore(layout).get_latest(second_edge.edge_id)
    assert second_edge is not None
    assert second_edge.continuation_job_id
    dispatcher.tick()
    second_continuation = dispatcher.get(second_edge.continuation_job_id)
    assert second_continuation is not None
    assert second_continuation.request.message_type == 'chain_continuation'
    assert 'second evidence' in second_continuation.request.body

    dispatcher.complete(second_edge.continuation_job_id, _decision(reply='final answer after two gemini passes'))

    first_edge = CallbackEdgeStore(layout).get_latest(first_edge.edge_id)
    second_edge = CallbackEdgeStore(layout).get_latest(second_edge.edge_id)
    assert first_edge is not None
    assert second_edge is not None
    assert first_edge.state is CallbackEdgeState.DONE
    assert second_edge.state is CallbackEdgeState.DONE

    root_snapshot = dispatcher.watch(b_job, start_line=0)
    assert root_snapshot['reply'] == 'final answer after two gemini passes'
    assert root_snapshot['visible_reply_source'] == 'message_bureau_reply'
    assert root_snapshot['completion_reason'] == 'task_complete'


def test_dispatcher_three_hop_callback_chain_propagates_sequential_continuations(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-callback-chain-three-hop'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini', 'droid')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    registry.upsert(_runtime('gemini', project_id=ctx.project_id, layout=layout, pid=103))
    registry.upsert(_runtime('droid', project_id=ctx.project_id, layout=layout, pid=104))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    a_job = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='root task',
            task_id='task-chain-three-hop',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()

    b_job = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='middle task b',
            task_id='task-chain-three-hop',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id
    edge_ab = CallbackEdgeStore(layout).get_latest_for_child_job(b_job)
    assert edge_ab is not None
    dispatcher.complete(a_job, _decision(reply='delegated to b'))
    dispatcher.tick()

    c_job = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='gemini',
            from_actor='claude',
            body='middle task c',
            task_id='task-chain-three-hop',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id
    edge_bc = CallbackEdgeStore(layout).get_latest_for_child_job(c_job)
    assert edge_bc is not None
    dispatcher.complete(b_job, _decision(reply='delegated to c'))
    dispatcher.tick()

    d_job = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='droid',
            from_actor='gemini',
            body='leaf task d',
            task_id='task-chain-three-hop',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id
    edge_cd = CallbackEdgeStore(layout).get_latest_for_child_job(d_job)
    assert edge_cd is not None
    dispatcher.complete(c_job, _decision(reply='delegated to d'))
    dispatcher.tick()
    dispatcher.complete(d_job, _decision(reply='leaf result'))

    edge_cd = CallbackEdgeStore(layout).get_latest(edge_cd.edge_id)
    assert edge_cd is not None and edge_cd.continuation_job_id
    dispatcher.tick()
    dispatcher.complete(edge_cd.continuation_job_id, _decision(reply='c final with leaf result'))
    edge_cd = CallbackEdgeStore(layout).get_latest(edge_cd.edge_id)
    assert edge_cd is not None
    assert edge_cd.state is CallbackEdgeState.DONE

    edge_bc = CallbackEdgeStore(layout).get_latest(edge_bc.edge_id)
    assert edge_bc is not None and edge_bc.continuation_job_id
    dispatcher.tick()
    dispatcher.complete(edge_bc.continuation_job_id, _decision(reply='b final with c final'))
    edge_bc = CallbackEdgeStore(layout).get_latest(edge_bc.edge_id)
    assert edge_bc is not None
    assert edge_bc.state is CallbackEdgeState.DONE

    edge_ab = CallbackEdgeStore(layout).get_latest(edge_ab.edge_id)
    assert edge_ab is not None and edge_ab.continuation_job_id
    dispatcher.tick()
    dispatcher.complete(edge_ab.continuation_job_id, _decision(reply='a final with b final'))
    edge_ab = CallbackEdgeStore(layout).get_latest(edge_ab.edge_id)
    assert edge_ab is not None
    assert edge_ab.state is CallbackEdgeState.DONE

    root_snapshot = dispatcher.watch(a_job, start_line=0)
    assert root_snapshot['reply'] == 'a final with b final'
    assert root_snapshot['visible_reply_source'] == 'message_bureau_reply'
    assert root_snapshot['completion_reason'] == 'task_complete'


def test_dispatcher_callback_repair_submits_missing_continuation_once(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-callback-repair'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    parent_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='root task',
            task_id='task-repair',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()
    child_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='child task',
            task_id='task-repair',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id
    edge = CallbackEdgeStore(layout).get_latest_for_child_job(child_job_id)
    assert edge is not None
    dispatcher.complete(parent_job_id, _decision(reply='delegated'))
    dispatcher.tick()

    terminal_child = dispatcher.complete(child_job_id, _decision(reply='child result'))
    edge = CallbackEdgeStore(layout).get_latest(edge.edge_id)
    assert edge is not None and edge.continuation_job_id
    reply = ReplyStore(layout).list_message(edge.child_message_id)[0]

    crash_window_store = CallbackEdgeStore(layout)
    crash_window_store.append(
        replace(
            edge,
            state=CallbackEdgeState.CHILD_COMPLETED,
            child_reply_id=reply.reply_id,
            child_status=terminal_child.status.value,
            continuation_job_id=None,
            continuation_message_id=None,
            updated_at='2026-03-30T00:00:11Z',
        )
    )

    dispatcher.tick()
    repaired = CallbackEdgeStore(layout).get_latest(edge.edge_id)
    assert repaired is not None
    assert repaired.state is CallbackEdgeState.CONTINUATION_SUBMITTED
    assert repaired.continuation_job_id
    first_continuation = repaired.continuation_job_id

    dispatcher.tick()
    repaired_again = CallbackEdgeStore(layout).get_latest(edge.edge_id)
    assert repaired_again is not None
    assert repaired_again.continuation_job_id == first_continuation


def test_dispatcher_callback_repair_uses_persisted_child_reply_from_pending_edge(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-callback-repair-pending'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    parent_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='root task',
            task_id='task-repair-pending',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()
    child_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='child task',
            task_id='task-repair-pending',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id
    edge = CallbackEdgeStore(layout).get_latest_for_child_job(child_job_id)
    assert edge is not None
    dispatcher.complete(parent_job_id, _decision(reply='delegated'))
    dispatcher.tick()

    decision = _decision(reply='child result')
    running_child = dispatcher.get(child_job_id)
    assert running_child is not None
    terminal_child, terminal_decision, _ = persist_terminal_completion(
        dispatcher,
        running_child,
        decision,
        finished_at=decision.finished_at,
    )
    dispatcher._message_bureau.record_attempt_terminal(
        terminal_child,
        terminal_decision,
        finished_at=decision.finished_at,
    )
    reply_id = dispatcher._message_bureau.record_reply(
        terminal_child,
        terminal_decision,
        finished_at=decision.finished_at,
        deliver_to_caller=False,
    )
    assert reply_id is not None
    reply = ReplyStore(layout).get_latest(reply_id)
    assert reply is not None
    assert CallbackEdgeStore(layout).get_latest(edge.edge_id).state is CallbackEdgeState.PENDING

    dispatcher.tick()
    repaired = CallbackEdgeStore(layout).get_latest(edge.edge_id)
    assert repaired is not None
    assert repaired.state is CallbackEdgeState.CONTINUATION_SUBMITTED
    assert repaired.child_reply_id == reply.reply_id
    assert repaired.child_status == terminal_child.status.value
    assert repaired.continuation_job_id


def test_dispatcher_callback_repair_reuses_existing_continuation_job(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-callback-repair-existing-continuation'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    parent_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='root task',
            task_id='task-repair-existing',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()
    child_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='child task',
            task_id='task-repair-existing',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id
    edge = CallbackEdgeStore(layout).get_latest_for_child_job(child_job_id)
    assert edge is not None
    dispatcher.complete(parent_job_id, _decision(reply='delegated'))
    dispatcher.tick()
    terminal_child = dispatcher.complete(child_job_id, _decision(reply='child result'))
    completed_edge = CallbackEdgeStore(layout).get_latest(edge.edge_id)
    assert completed_edge is not None and completed_edge.continuation_job_id
    reply = ReplyStore(layout).list_message(edge.child_message_id)[0]
    codex_job_count = len(dispatcher._job_store.list_agent('codex'))

    CallbackEdgeStore(layout).append(
        replace(
            edge,
            state=CallbackEdgeState.CHILD_COMPLETED,
            child_reply_id=reply.reply_id,
            child_status=terminal_child.status.value,
            continuation_job_id=None,
            continuation_message_id=None,
            updated_at='2026-03-30T00:00:13Z',
        )
    )

    dispatcher.tick()
    repaired = CallbackEdgeStore(layout).get_latest(edge.edge_id)
    assert repaired is not None
    assert repaired.state is CallbackEdgeState.CONTINUATION_SUBMITTED
    assert repaired.continuation_job_id == completed_edge.continuation_job_id
    latest_codex_jobs = dispatcher._job_store.list_agent('codex')
    latest_codex_job_ids = {job.job_id for job in latest_codex_jobs}
    original_codex_job_ids = {job.job_id for job in dispatcher._job_store.list_agent('codex')[:codex_job_count]}
    assert completed_edge.continuation_job_id in latest_codex_job_ids
    assert latest_codex_job_ids == original_codex_job_ids


def test_dispatcher_callback_has_no_elapsed_time_business_timeout(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-callback-no-timeout'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    now = {'value': '2026-03-30T00:00:00Z'}
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: now['value'])

    parent_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='root task',
            task_id='task-timeout',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()
    child_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='child task',
            task_id='task-timeout',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id
    edge = CallbackEdgeStore(layout).get_latest_for_child_job(child_job_id)
    assert edge is not None
    assert edge.timeout_at is None
    dispatcher.complete(parent_job_id, _decision(reply='delegated'))

    now['value'] = '2026-04-30T00:00:02Z'
    dispatcher.tick()

    edge = CallbackEdgeStore(layout).get_latest(edge.edge_id)
    assert edge is not None
    assert edge.state is CallbackEdgeState.PENDING
    parent_message = MessageStore(layout).get_latest(edge.parent_message_id)
    assert parent_message is not None
    assert parent_message.message_state is MessageState.RUNNING
    assert ReplyStore(layout).list_message(edge.parent_message_id) == []

    dispatcher.complete(child_job_id, _decision(reply='eventual child result'))
    edge = CallbackEdgeStore(layout).get_latest(edge.edge_id)
    assert edge is not None
    assert edge.state is CallbackEdgeState.CONTINUATION_SUBMITTED


def test_dispatcher_restricts_workflow_chain_to_assigned_reviewer_and_propagates_policy(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / 'repo-restricted-workflow-chain'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    worker_workspace = layout.workspace_path('codex')
    worker_workspace.mkdir(parents=True)
    subprocess.run(['git', 'init'], cwd=worker_workspace, check=True, capture_output=True)
    subprocess.run(
        ['git', 'config', 'user.name', 'Test User'],
        cwd=worker_workspace,
        check=True,
    )
    subprocess.run(
        ['git', 'config', 'user.email', 'test@example.com'],
        cwd=worker_workspace,
        check=True,
    )
    (worker_workspace / 'result.txt').write_text('review me\n', encoding='utf-8')
    subprocess.run(['git', 'add', '.'], cwd=worker_workspace, check=True)
    subprocess.run(['git', 'commit', '-m', 'base'], cwd=worker_workspace, check=True)
    (worker_workspace / 'result.txt').write_text('review this tree\n', encoding='utf-8')
    for index, agent_name in enumerate(config.agents, start=1):
        registry.upsert(_runtime(agent_name, project_id=ctx.project_id, layout=layout, pid=100 + index))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    parent_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='system',
            body='implement then review',
            task_id='task-restricted-chain',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={
                'allowed_chain_targets': ['claude'],
                'bind_chain_workspace_tree': True,
            },
        )
    ).jobs[0].job_id
    dispatcher.tick()

    with pytest.raises(DispatchError, match='only use ask --chain'):
        dispatcher.submit(
            MessageEnvelope(
                project_id=ctx.project_id,
                to_agent='claude',
                from_actor='codex',
                body='silent bypass',
                task_id='task-restricted-chain',
                reply_to=None,
                message_type='ask',
                delivery_scope=DeliveryScope.SINGLE,
                silence_on_success=True,
            )
        )
    with pytest.raises(DispatchError, match='not the assigned reviewer'):
        dispatcher.submit(
            MessageEnvelope(
                project_id=ctx.project_id,
                to_agent='gemini',
                from_actor='codex',
                body='wrong target',
                task_id='task-restricted-chain',
                reply_to=None,
                message_type='ask',
                delivery_scope=DeliveryScope.SINGLE,
                route_options={'mode': 'chain'},
            )
        )

    child_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='review current node',
            task_id='task-restricted-chain',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id
    dispatcher.complete(parent_job_id, _decision(reply='delegated'))
    dispatcher.tick()
    dispatcher.complete(child_job_id, _decision(reply='status: rework_required'))

    edge = CallbackEdgeStore(layout).get_latest_for_child_job(child_job_id)
    assert edge is not None and edge.continuation_job_id
    assert edge.diagnostics['review_workspace_path'] == str(worker_workspace.resolve())
    assert str(edge.diagnostics['review_tree_digest']).startswith('git-tree:sha1:')
    dispatcher.tick()
    continuation = dispatcher.get(edge.continuation_job_id)
    assert continuation is not None
    assert continuation.workspace_path == str(worker_workspace)
    assert continuation.request.route_options['allowed_chain_targets'] == ['claude']
    assert continuation.request.route_options['bind_chain_workspace_tree'] is True
    first_tree_digest = edge.diagnostics['review_tree_digest']
    (worker_workspace / 'result.txt').write_text('review repaired tree\n', encoding='utf-8')
    recheck_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='review repaired node',
            task_id='task-restricted-chain',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id
    recheck_edge = CallbackEdgeStore(layout).get_latest_for_child_job(recheck_job_id)
    assert recheck_edge is not None
    assert recheck_edge.diagnostics['review_workspace_path'] == str(worker_workspace.resolve())
    assert recheck_edge.diagnostics['review_tree_digest'] != first_tree_digest


def test_dispatcher_callback_rejects_depth_limit(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-callback-depth'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini', 'opencode')
    object.__setattr__(config, 'max_callback_depth', 2)
    registry = AgentRegistry(layout, config)
    for index, agent_name in enumerate(config.agents, start=1):
        registry.upsert(_runtime(agent_name, project_id=ctx.project_id, layout=layout, pid=100 + index))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    a_job = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='root task',
            task_id='task-depth',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()
    b_job = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='middle task',
            task_id='task-depth',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id
    dispatcher.complete(a_job, _decision(reply='delegated to b'))
    dispatcher.tick()
    c_job = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='gemini',
            from_actor='claude',
            body='leaf task',
            task_id='task-depth',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id
    dispatcher.complete(b_job, _decision(reply='delegated to c'))
    dispatcher.tick()

    with pytest.raises(DispatchError, match='max chain depth 2'):
        dispatcher.submit(
            MessageEnvelope(
                project_id=ctx.project_id,
                to_agent='opencode',
                from_actor='gemini',
                body='too deep',
                task_id='task-depth',
                reply_to=None,
                message_type='ask',
                delivery_scope=DeliveryScope.SINGLE,
                route_options={'mode': 'chain'},
            )
        )

    assert CallbackEdgeStore(layout).get_latest_for_child_job(c_job) is not None
    assert CallbackEdgeStore(layout).get_latest_for_child_job('job_missing') is None


def test_dispatcher_callback_rejects_actor_cycle(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-callback-cycle'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    registry.upsert(_runtime('gemini', project_id=ctx.project_id, layout=layout, pid=103))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    a_job = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='root task',
            task_id='task-cycle',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()
    b_job = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='middle task',
            task_id='task-cycle',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id
    dispatcher.complete(a_job, _decision(reply='delegated to b'))
    dispatcher.tick()
    dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='gemini',
            from_actor='claude',
            body='leaf task',
            task_id='task-cycle',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    )
    dispatcher.complete(b_job, _decision(reply='delegated to c'))
    dispatcher.tick()

    with pytest.raises(DispatchError, match='cycle detected'):
        dispatcher.submit(
            MessageEnvelope(
                project_id=ctx.project_id,
                to_agent='codex',
                from_actor='gemini',
                body='cycle back',
                task_id='task-cycle',
                reply_to=None,
                message_type='ask',
                delivery_scope=DeliveryScope.SINGLE,
                route_options={'mode': 'chain'},
            )
        )


def test_dispatcher_callback_continuation_submit_failure_marks_edge_failed(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-callback-submit-failure'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    parent_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='root task',
            task_id='task-submit-failure',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()
    child_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='child task',
            task_id='task-submit-failure',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id
    edge = CallbackEdgeStore(layout).get_latest_for_child_job(child_job_id)
    assert edge is not None
    dispatcher.complete(parent_job_id, _decision(reply='delegated'))
    dispatcher.tick()

    object.__setattr__(config, 'agents', {'claude': config.agents['claude']})
    dispatcher.complete(child_job_id, _decision(reply='child result'))

    edge = CallbackEdgeStore(layout).get_latest(edge.edge_id)
    assert edge is not None
    assert edge.state is CallbackEdgeState.FAILED
    assert edge.continuation_job_id is None
    parent_message = MessageStore(layout).get_latest(edge.parent_message_id)
    assert parent_message is not None
    assert parent_message.message_state is MessageState.FAILED
    replies = ReplyStore(layout).list_message(edge.parent_message_id)
    assert len(replies) == 1
    assert replies[0].terminal_status is ReplyTerminalStatus.FAILED
    assert replies[0].diagnostics.get('reason') == 'chain_continuation_submit_failed'


def test_dispatcher_rejects_cmd_sender(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-cmd-caller'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    with pytest.raises(Exception, match='unknown sender agent: cmd'):
        dispatcher.submit(
            MessageEnvelope(
                project_id=ctx.project_id,
                to_agent='codex',
                from_actor='cmd',
                body='hello from cmd',
                task_id='task-cmd-1',
                reply_to=None,
                message_type='ask',
                delivery_scope=DeliveryScope.SINGLE,
            )
        )


def test_dispatcher_queue_summary_reflects_mailbox_state_and_pending_reply(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-queue-summary'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='hello',
            task_id='task-3',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    job_id = receipt.jobs[0].job_id
    dispatcher.tick()

    queue_running = dispatcher.queue('codex', detail=True)
    agent_running = queue_running['agent']
    assert agent_running['agent_name'] == 'codex'
    assert agent_running['mailbox_state'] == 'delivering'
    assert agent_running['runtime_state'] == 'busy'
    assert agent_running['runtime_health'] == 'healthy'
    assert agent_running['queue_depth'] == 1
    assert agent_running['active']['job_id'] == job_id
    assert agent_running['active']['event_type'] == 'task_request'
    assert agent_running['execution_phase'] == 'injecting'
    assert agent_running['execution_phase_reason'] == 'request_anchor_not_seen'

    completion = dispatcher._snapshot_writer.load(job_id)
    assert completion is not None
    completion.state.anchor_seen = True
    dispatcher._snapshot_writer.write_completion(
        job_id=completion.job_id,
        agent_name=completion.agent_name,
        profile_family=completion.profile_family,
        state=completion.state,
        decision=completion.latest_decision,
        updated_at=completion.updated_at,
        reply_preview=completion.latest_reply_preview,
    )
    queue_anchored = dispatcher.queue('codex', detail=True)['agent']
    assert queue_anchored['execution_phase'] == 'unknown'
    assert queue_anchored['execution_phase_reason'] == 'provider_identity_mismatch'

    dispatcher.complete(job_id, _decision(reply='reply for claude'))

    queue_reply = dispatcher.queue('claude', detail=True)
    agent_reply = queue_reply['agent']
    assert agent_reply['agent_name'] == 'claude'
    assert agent_reply['mailbox_state'] == 'blocked'
    assert agent_reply['runtime_state'] == 'idle'
    assert agent_reply['runtime_health'] == 'healthy'
    assert agent_reply['queue_depth'] == 1
    assert agent_reply['pending_reply_count'] == 1
    assert agent_reply['queued_events'][0]['event_type'] == 'task_reply'
    assert agent_reply['execution_phase'] == 'reply_queued'
    assert agent_reply['execution_phase_reason'] == 'reply_delivery_pending'

    queue_all = dispatcher.queue('all')
    assert queue_all['target'] == 'all'
    assert queue_all['total_queue_depth'] == 1
    assert queue_all['queued_agent_count'] == 1
    assert {item['runtime_state'] for item in queue_all['agents']} == {'idle', 'stopped'}
    assert {item['runtime_health'] for item in queue_all['agents']} == {'healthy', 'stopped'}

    dispatcher.tick()
    delivering_reply = dispatcher.queue('claude', detail=True)['agent']
    assert delivering_reply['execution_phase'] == 'reply_delivering'
    assert delivering_reply['execution_phase_reason'] == 'reply_delivery_running'


def test_dispatcher_queue_summary_ignores_stale_cmd_mailbox_residue(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-cmd-queue-summary'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    stale_mailbox_path = layout.ccbd_mailboxes_dir / 'cmd' / 'mailbox.json'
    stale_mailbox_path.parent.mkdir(parents=True, exist_ok=True)
    stale_mailbox_path.write_text(
        json.dumps(
            {
                'schema_version': 1,
                'record_type': 'mailbox_record',
                'mailbox_id': 'mbx_cmd',
                'agent_name': 'cmd',
                'active_inbound_event_id': 'iev_cmd',
                'queue_depth': 1,
                'pending_reply_count': 1,
                'last_inbound_started_at': None,
                'last_inbound_finished_at': None,
                'mailbox_state': 'blocked',
                'lease_version': 1,
                'updated_at': '2026-03-30T00:00:00Z',
            }
        ),
        encoding='utf-8',
    )
    stale_inbox_path = layout.ccbd_mailboxes_dir / 'cmd' / 'inbox.jsonl'
    stale_inbox_path.parent.mkdir(parents=True, exist_ok=True)
    stale_inbox_path.write_text(
        json.dumps(
            {
                'schema_version': 1,
                'record_type': 'inbound_event_record',
                'inbound_event_id': 'iev_cmd',
                'agent_name': 'cmd',
                'event_type': 'task_reply',
                'message_id': 'msg_cmd',
                'attempt_id': 'att_cmd',
                'payload_ref': 'reply:rep_cmd',
                'priority': 10,
                'status': 'queued',
                'created_at': '2026-03-30T00:00:00Z',
                'started_at': None,
                'finished_at': None,
            }
        )
        + '\n',
        encoding='utf-8',
    )

    with pytest.raises(ValueError, match='unknown mailbox target: cmd'):
        dispatcher.queue('cmd')

    queue_all = dispatcher.queue('all')
    assert {item['agent_name'] for item in queue_all['agents']} == {'claude', 'codex', 'gemini'}


def test_dispatcher_trace_submission_returns_message_attempt_reply_job_chain(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-trace-submission'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='all',
            from_actor='user',
            body='hello everyone',
            task_id='task-trace-sub',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.BROADCAST,
        )
    )
    assert receipt.submission_id is not None

    dispatcher.tick()
    for accepted in receipt.jobs:
        dispatcher.complete(accepted.job_id, _decision(reply=f'done for {accepted.agent_name}'))

    payload = dispatcher.trace(receipt.submission_id)

    assert payload['target'] == receipt.submission_id
    assert payload['resolved_kind'] == 'submission'
    assert payload['submission_id'] == receipt.submission_id
    assert payload['message_count'] == 1
    assert payload['attempt_count'] == 2
    assert payload['reply_count'] == 2
    assert payload['event_count'] == 2
    assert payload['job_count'] == 2
    assert payload['messages'][0]['target_agents'] == ['claude', 'codex']
    assert {item['job_id'] for item in payload['attempts']} == {job.job_id for job in receipt.jobs}
    assert {item['terminal_status'] for item in payload['replies']} == {'completed'}
    assert {item['event_type'] for item in payload['events']} == {'task_request'}
    assert {item['agent_name'] for item in payload['jobs']} == {'claude', 'codex'}


def test_dispatcher_resubmit_creates_new_message_with_origin_lineage(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-resubmit-lineage'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='hello',
            task_id='task-resubmit',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    original_job_id = receipt.jobs[0].job_id
    dispatcher.tick()
    dispatcher.complete(original_job_id, _decision(status=CompletionStatus.INCOMPLETE, reply='need retry'))

    original_message = MessageStore(layout).list_all()[-1]
    payload = dispatcher.resubmit(original_message.message_id)

    assert payload['original_message_id'] == original_message.message_id
    assert str(payload['message_id']).startswith('msg_')
    assert payload['message_id'] != original_message.message_id
    assert len(payload['jobs']) == 1
    assert payload['jobs'][0]['agent_name'] == 'codex'

    new_message = MessageStore(layout).get_latest(payload['message_id'])
    assert new_message is not None
    assert new_message.origin_message_id == original_message.message_id
    assert new_message.message_state is MessageState.QUEUED

    attempts = AttemptStore(layout).list_message(payload['message_id'])
    assert len(attempts) == 1
    assert attempts[0].retry_index == 0
    assert attempts[0].attempt_state is AttemptState.PENDING

    codex_events = InboundEventStore(layout).list_agent('codex')
    assert codex_events[-1].message_id == payload['message_id']
    assert codex_events[-1].event_type is InboundEventType.TASK_REQUEST
    assert codex_events[-1].status is InboundEventStatus.QUEUED


def test_dispatcher_resubmit_rejects_message_with_active_attempts(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-resubmit-active'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='hello',
            task_id='task-resubmit-active',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    dispatcher.tick()
    original_message = MessageStore(layout).list_all()[-1]

    try:
        dispatcher.resubmit(original_message.message_id)
    except Exception as exc:
        assert 'active attempts' in str(exc)
    else:
        raise AssertionError('expected resubmit to reject active attempts')


def test_dispatcher_retry_creates_new_attempt_under_same_message(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-retry-lineage'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='hello',
            task_id='task-retry',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    original_job_id = receipt.jobs[0].job_id
    dispatcher.tick()
    dispatcher.complete(original_job_id, _decision(status=CompletionStatus.INCOMPLETE, reply='need retry'))

    original_attempt = AttemptStore(layout).get_latest_by_job_id(original_job_id)
    assert original_attempt is not None

    payload = dispatcher.retry(original_job_id)

    assert payload['target'] == original_job_id
    assert payload['message_id'] == original_attempt.message_id
    assert payload['original_attempt_id'] == original_attempt.attempt_id
    assert str(payload['attempt_id']).startswith('att_')
    assert payload['attempt_id'] != original_attempt.attempt_id
    assert str(payload['job_id']).startswith('job_')
    assert payload['job_id'] != original_job_id
    assert payload['agent_name'] == 'codex'
    assert payload['status'] == 'accepted'

    message = MessageStore(layout).get_latest(original_attempt.message_id)
    assert message is not None
    assert message.message_state is MessageState.QUEUED

    attempts = AttemptStore(layout).list_message(original_attempt.message_id)
    assert len(attempts) == 4
    latest_attempt = AttemptStore(layout).get_latest(payload['attempt_id'])
    assert latest_attempt is not None
    assert latest_attempt.retry_index == 1
    assert latest_attempt.attempt_state is AttemptState.PENDING
    assert latest_attempt.job_id == payload['job_id']
    retry_job = dispatcher.get(payload['job_id'])
    assert retry_job is not None
    assert retry_job.request.body_artifact is None

    codex_events = InboundEventStore(layout).list_agent('codex')
    assert codex_events[-1].message_id == original_attempt.message_id
    assert codex_events[-1].attempt_id == payload['attempt_id']
    assert codex_events[-1].event_type is InboundEventType.TASK_REQUEST
    assert codex_events[-1].status is InboundEventStatus.QUEUED


def test_dispatcher_retry_preserves_body_artifact_reference(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-retry-artifact'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')
    artifact_path = layout.ccbd_text_artifacts_dir / 'ask-request' / 'retry-body.txt'
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    artifact_text = 'full retry body'
    artifact_path.write_text(artifact_text, encoding='utf-8')

    import hashlib

    body_artifact = {
        'path': str(artifact_path),
        'bytes': len(artifact_text.encode('utf-8')),
        'sha256': hashlib.sha256(artifact_text.encode('utf-8')).hexdigest(),
    }
    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='short artifact stub',
            body_artifact=body_artifact,
            task_id='task-retry-artifact',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    original_job_id = receipt.jobs[0].job_id
    dispatcher.tick()
    dispatcher.complete(original_job_id, _decision(status=CompletionStatus.INCOMPLETE, reply='need retry'))

    payload = dispatcher.retry(original_job_id)

    retry_job = dispatcher.get(payload['job_id'])
    assert retry_job is not None
    assert retry_job.request.body == 'continue'
    assert retry_job.request.body_artifact == body_artifact


def test_dispatcher_retry_rejects_completed_attempt(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-retry-completed'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='hello',
            task_id='task-retry-completed',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    job_id = receipt.jobs[0].job_id
    dispatcher.tick()
    dispatcher.complete(job_id, _decision(status=CompletionStatus.COMPLETED, reply='done'))

    try:
        dispatcher.retry(job_id)
    except Exception as exc:
        assert 'completed attempts' in str(exc)
    else:
        raise AssertionError('expected retry to reject completed attempt')


def test_dispatcher_auto_retries_retryable_api_failures_before_delivering_failed_reply(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-auto-retry-api'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='retryable api failure test',
            task_id='task-auto-retry-api',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    message = MessageStore(layout).list_all()[-1]
    job_id = receipt.jobs[0].job_id

    for expected_retry_index in (1, 2):
        dispatcher.tick()
        dispatcher.complete(job_id, _failed_decision())

        claude_inbox = dispatcher.inbox('claude')
        assert claude_inbox['item_count'] == 0

        latest_attempts = {}
        for record in AttemptStore(layout).list_message(message.message_id):
            latest_attempts[record.attempt_id] = record
        pending_retry = next(
            attempt
            for attempt in latest_attempts.values()
            if attempt.retry_index == expected_retry_index and attempt.attempt_state is AttemptState.PENDING
        )
        job_id = pending_retry.job_id

    dispatcher.tick()
    dispatcher.complete(job_id, _failed_decision())

    claude_inbox = dispatcher.inbox('claude')
    assert claude_inbox['item_count'] == 1
    assert claude_inbox['head']['event_type'] == 'task_reply'

    latest_attempts = {}
    for record in AttemptStore(layout).list_message(message.message_id):
        latest_attempts[record.attempt_id] = record
    assert len(latest_attempts) == 3
    assert {attempt.retry_index for attempt in latest_attempts.values()} == {0, 1, 2}
    assert {attempt.attempt_state for attempt in latest_attempts.values()} == {AttemptState.FAILED}

    replies = ReplyStore(layout).list_message(message.message_id)
    assert len(replies) == 1
    assert replies[0].terminal_status is ReplyTerminalStatus.FAILED
    assert 'failed after 3 attempts' in replies[0].reply
    assert 'another healthy registered agent' in replies[0].reply

    ack = dispatcher.ack_reply('claude')
    assert ack['reply_terminal_status'] == 'failed'
    assert 'failed after 3 attempts' in ack['reply']


def test_dispatcher_delivers_one_empty_result_notice_without_auto_retry(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-empty-result-notice'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='empty provider reply notice test',
            task_id='task-empty-result-notice',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    message = MessageStore(layout).list_all()[-1]
    job_id = receipt.jobs[0].job_id

    dispatcher.tick()
    dispatcher.complete(job_id, _empty_provider_reply_decision())

    # First finalized empty outcome: one notice, zero automatic retries.
    claude_inbox = dispatcher.inbox('claude')
    assert claude_inbox['item_count'] == 1
    assert claude_inbox['head']['event_type'] == 'task_reply'

    latest_attempts = {}
    for record in AttemptStore(layout).list_message(message.message_id):
        latest_attempts[record.attempt_id] = record
    assert len(latest_attempts) == 1
    assert {attempt.retry_index for attempt in latest_attempts.values()} == {0}
    assert {attempt.attempt_state for attempt in latest_attempts.values()} == {AttemptState.INCOMPLETE}

    replies = ReplyStore(layout).list_message(message.message_id)
    assert len(replies) == 1
    assert replies[0].terminal_status is ReplyTerminalStatus.INCOMPLETE
    assert replies[0].diagnostics['notice'] is True
    assert replies[0].diagnostics['notice_kind'] == 'empty_result'
    assert replies[0].diagnostics['decision_diagnostics']['notice_job_id'] == job_id
    assert 'received no usable reply body' in replies[0].reply
    assert job_id in replies[0].reply
    assert 'incomplete/task_complete_empty_reply' in replies[0].reply
    assert 'turn-empty-provider-reply' in replies[0].reply
    assert 'ccb screen codex' in replies[0].reply
    assert f'ccb trace {job_id}' in replies[0].reply

    # Repeated terminal events must not duplicate the notice.
    dispatcher.complete(job_id, _empty_provider_reply_decision())
    assert len(ReplyStore(layout).list_message(message.message_id)) == 1

    # Daemon restart must not duplicate the notice either.
    restarted = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:01:00Z')
    restarted.complete(job_id, _empty_provider_reply_decision())
    assert len(ReplyStore(layout).list_message(message.message_id)) == 1
    assert restarted.inbox('claude')['item_count'] == 1

    ack = dispatcher.ack_reply('claude')
    assert ack['reply_terminal_status'] == 'incomplete'


def test_dispatcher_superseded_incomplete_empty_result_yields_notice_not_empty_reply(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / 'repo-superseded-empty-result-notice'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='superseded probe',
            task_id='task-superseded-empty-result',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    message = MessageStore(layout).list_all()[-1]
    job_id = receipt.jobs[0].job_id
    dispatcher.tick()
    dispatcher.complete(
        job_id,
        CompletionDecision(
            terminal=True,
            status=CompletionStatus.INCOMPLETE,
            reason='omp_request_superseded',
            confidence=CompletionConfidence.DEGRADED,
            reply='',
            anchor_seen=True,
            reply_started=False,
            reply_stable=False,
            provider_turn_ref='turn-superseded',
            source_cursor=None,
            finished_at='2026-03-30T00:00:10Z',
            diagnostics={'superseded_by': 'unmanaged_input'},
        ),
    )

    inbox = dispatcher.inbox('claude')
    assert inbox['item_count'] == 1
    assert inbox['head']['event_type'] == 'task_reply'
    replies = ReplyStore(layout).list_message(message.message_id)
    assert len(replies) == 1
    assert replies[0].diagnostics['notice_kind'] == 'empty_result'
    assert 'received no usable reply body' in replies[0].reply
    assert 'incomplete/omp_request_superseded' in replies[0].reply
    attempts_by_id = {
        record.attempt_id: record for record in AttemptStore(layout).list_message(message.message_id)
    }
    assert len(attempts_by_id) == 1
    assert next(iter(attempts_by_id.values())).attempt_state is AttemptState.INCOMPLETE


def test_dispatcher_pure_empty_result_never_auto_retries_despite_retryable_diagnostic(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / 'repo-pure-empty-no-retry-bypass'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='pure empty retry bypass probe',
            task_id='task-pure-empty-retry-bypass',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    message = MessageStore(layout).list_all()[-1]
    job_id = receipt.jobs[0].job_id
    dispatcher.tick()
    dispatcher.complete(
        job_id,
        CompletionDecision(
            terminal=True,
            status=CompletionStatus.INCOMPLETE,
            reason='task_complete_empty_reply',
            confidence=CompletionConfidence.DEGRADED,
            reply='',
            anchor_seen=True,
            reply_started=False,
            reply_stable=False,
            provider_turn_ref='turn-pure-empty',
            source_cursor=None,
            finished_at='2026-03-30T00:00:10Z',
            diagnostics={'error_type': 'empty_provider_reply', 'delivery_retryable': True},
        ),
    )

    # Zero automatic retry jobs, zero reactivation; one caller notice.
    attempts_by_id = {
        record.attempt_id: record for record in AttemptStore(layout).list_message(message.message_id)
    }
    assert len(attempts_by_id) == 1
    assert next(iter(attempts_by_id.values())).retry_index == 0
    assert next(iter(attempts_by_id.values())).attempt_state is AttemptState.INCOMPLETE
    assert dispatcher._state.active_job('codex') is None
    replies = ReplyStore(layout).list_message(message.message_id)
    assert len(replies) == 1
    assert replies[0].diagnostics['notice_kind'] == 'empty_result'
    assert 'received no usable reply body' in replies[0].reply
    for _ in range(3):
        dispatcher.tick()
    assert len({record.attempt_id for record in AttemptStore(layout).list_message(message.message_id)}) == 1


def test_chain_caller_receives_notice_when_final_continuation_is_empty(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-chain-empty-continuation-notice'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    parent_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='root task',
            task_id='task-chain-empty-continuation',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    ).jobs[0].job_id
    dispatcher.tick()
    child_job_id = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='child task',
            task_id='task-chain-empty-continuation',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'mode': 'chain'},
        )
    ).jobs[0].job_id
    edge = CallbackEdgeStore(layout).get_latest_for_child_job(child_job_id)
    assert edge is not None
    dispatcher.complete(parent_job_id, _decision(reply='delegated'))
    dispatcher.tick()
    dispatcher.complete(child_job_id, _decision(reply='child done'))

    edge = CallbackEdgeStore(layout).get_latest(edge.edge_id)
    assert edge is not None
    assert edge.continuation_job_id

    # The final continuation turn ends with an empty body: the original
    # caller must receive the inspection notice, not a silent empty reply.
    dispatcher.complete(edge.continuation_job_id, _empty_provider_reply_decision())
    final_edge = CallbackEdgeStore(layout).get_latest(edge.edge_id)
    assert final_edge is not None
    assert final_edge.state is CallbackEdgeState.DONE
    watch = dispatcher.watch(parent_job_id, start_line=0)
    assert 'received no usable reply body' in watch['reply']
    assert 'incomplete/task_complete_empty_reply' in watch['reply']

def test_dispatcher_auto_retries_retryable_delivery_incomplete_before_delivering_reply(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-auto-retry-delivery-incomplete'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='retry delivery after missing session',
            task_id='task-auto-retry-delivery-incomplete',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    message = MessageStore(layout).list_all()[-1]
    job_id = receipt.jobs[0].job_id

    dispatcher.tick()
    dispatcher.complete(job_id, _retryable_delivery_incomplete_decision())

    claude_inbox = dispatcher.inbox('claude')
    assert claude_inbox['item_count'] == 0

    attempts = {record.attempt_id: record for record in AttemptStore(layout).list_message(message.message_id)}
    retry_attempt = next(attempt for attempt in attempts.values() if attempt.retry_index == 1)
    retry_job = dispatcher.get(retry_attempt.job_id)

    assert retry_attempt.attempt_state is AttemptState.PENDING
    assert retry_job is not None
    assert retry_job.request.body == 'retry delivery after missing session'
    assert retry_job.provider_options.get('retry_delivery_mode') != 'continue'
    assert retry_job.provider_options['retry_source_job_id'] == job_id


def test_dispatcher_auto_retries_resumable_pane_failures_before_delivering_failed_reply(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-auto-retry-runtime-pane'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='retryable pane failure test',
            task_id='task-auto-retry-pane',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    message = MessageStore(layout).list_all()[-1]
    job_id = receipt.jobs[0].job_id

    for expected_retry_index in (1, 2):
        dispatcher.tick()
        dispatcher.complete(job_id, _failed_decision(reason='pane_dead'))

        claude_inbox = dispatcher.inbox('claude')
        assert claude_inbox['item_count'] == 0

        latest_attempts = {}
        for record in AttemptStore(layout).list_message(message.message_id):
            latest_attempts[record.attempt_id] = record
        pending_retry = next(
            attempt
            for attempt in latest_attempts.values()
            if attempt.retry_index == expected_retry_index and attempt.attempt_state is AttemptState.PENDING
        )
        job_id = pending_retry.job_id

    dispatcher.tick()
    dispatcher.complete(job_id, _failed_decision(reason='pane_dead'))

    claude_inbox = dispatcher.inbox('claude')
    assert claude_inbox['item_count'] == 1
    assert claude_inbox['head']['event_type'] == 'task_reply'

    latest_attempts = {}
    for record in AttemptStore(layout).list_message(message.message_id):
        latest_attempts[record.attempt_id] = record
    assert len(latest_attempts) == 3
    assert {attempt.retry_index for attempt in latest_attempts.values()} == {0, 1, 2}
    assert {attempt.attempt_state for attempt in latest_attempts.values()} == {AttemptState.FAILED}

    replies = ReplyStore(layout).list_message(message.message_id)
    assert len(replies) == 1
    assert replies[0].terminal_status is ReplyTerminalStatus.FAILED
    assert 'runtime/pane could not be recovered' in replies[0].reply
    assert 'another healthy registered agent' in replies[0].reply

    ack = dispatcher.ack_reply('claude')
    assert ack['reply_terminal_status'] == 'failed'
    assert 'runtime/pane could not be recovered' in ack['reply']


def test_dispatcher_auto_retry_uses_continue_after_attempt_entered_context(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-auto-retry-continue'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='keep the full original request body',
            task_id='task-auto-retry-continue',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    message = MessageStore(layout).list_all()[-1]
    job_id = receipt.jobs[0].job_id

    dispatcher.tick()
    dispatcher.complete(job_id, _failed_decision(reason='pane_dead'))

    latest_attempts = {record.attempt_id: record for record in AttemptStore(layout).list_message(message.message_id)}
    retry_attempt = next(attempt for attempt in latest_attempts.values() if attempt.retry_index == 1)
    retry_job = dispatcher.get(retry_attempt.job_id)

    assert retry_job is not None
    assert retry_job.request.body == 'continue'
    assert retry_job.provider_options['retry_delivery_mode'] == 'continue'
    assert retry_job.provider_options['retry_source_job_id'] == job_id


def test_dispatcher_auto_retry_replays_original_request_when_attempt_never_entered_context(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-auto-retry-original'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='original request body must be preserved',
            task_id='task-auto-retry-original',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    message = MessageStore(layout).list_all()[-1]
    job_id = receipt.jobs[0].job_id

    dispatcher.tick()
    dispatcher.complete(
        job_id,
        replace(
            _failed_decision(reason='pane_unavailable'),
            anchor_seen=False,
            reply_started=False,
            reply_stable=False,
        ),
    )

    latest_attempts = {record.attempt_id: record for record in AttemptStore(layout).list_message(message.message_id)}
    retry_attempt = next(attempt for attempt in latest_attempts.values() if attempt.retry_index == 1)
    retry_job = dispatcher.get(retry_attempt.job_id)

    assert retry_job is not None
    assert retry_job.request.body == 'original request body must be preserved'
    assert retry_job.provider_options.get('retry_delivery_mode') != 'continue'
    assert retry_job.provider_options['retry_source_job_id'] == job_id


def test_dispatcher_timeout_delivers_inspection_notice_to_caller(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-timeout-notice'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))

    class StepClock:
        def __init__(self, *values: str) -> None:
            self._values = list(values)
            self._index = 0
            self._last = values[-1] if values else '2026-03-30T00:00:00Z'

        def __call__(self) -> str:
            if self._index < len(self._values):
                self._last = self._values[self._index]
                self._index += 1
            return self._last

    class SilentExecutionService:
        def start(self, job, *, runtime_context=None) -> None:
            del job, runtime_context

        def cancel(self, job_id: str) -> None:
            del job_id

        def finish(self, job_id: str) -> None:
            del job_id

        def acknowledge(self, job_id: str) -> None:
            del job_id

        def acknowledge_item(self, job_id: str, *, event_seq: int | None) -> None:
            del job_id, event_seq

        def poll(self):
            return ()

    clock = StepClock(
        '2026-03-30T00:00:00Z',
        '2026-03-30T00:00:00Z',
        '2026-03-30T00:00:00Z',
        '2026-03-30T00:00:00Z',
        '2026-03-30T00:00:02Z',
        '2026-03-30T00:00:02Z',
    )
    provider_catalog = build_default_provider_catalog()
    dispatcher = JobDispatcher(
        layout,
        config,
        registry,
        execution_service=SilentExecutionService(),
        completion_tracker=CompletionTrackerService(config, provider_catalog, request_timeout_s=1.0),
        provider_catalog=provider_catalog,
        clock=clock,
    )

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='this task may legitimately run for a long time',
            task_id='task-timeout-notice',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    message = MessageStore(layout).list_all()[-1]
    job_id = receipt.jobs[0].job_id

    started = dispatcher.tick()
    assert len(started) == 1
    assert started[0].job_id == job_id

    completed = dispatcher.poll_completions()
    assert len(completed) == 1
    assert completed[0].job_id == job_id

    replies = ReplyStore(layout).list_message(message.message_id)
    assert len(replies) == 1
    assert replies[0].terminal_status is ReplyTerminalStatus.INCOMPLETE
    assert 'timed out before a confirmed terminal reply' in replies[0].reply
    assert job_id in replies[0].reply

    ack = dispatcher.ack_reply('claude')
    assert ack['reply_terminal_status'] == 'incomplete'
    assert 'timed out before a confirmed terminal reply' in ack['reply']


def test_ccbd_keeps_a_silent_ask_running_past_the_old_heartbeat_limit(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-job-heartbeat'
    ctx = _bootstrap_test_project(project_root)
    (ctx.config_dir / 'ccb.config').write_text('codex:codex, claude:claude\n', encoding='utf-8')
    now = '2026-03-30T00:00:00Z'
    app = CcbdApp(project_root, clock=lambda: now)
    layout = app.paths
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=app.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=app.project_id, layout=layout, pid=102))

    class SilentExecutionService:
        def __init__(self) -> None:
            self.updates: list[ExecutionUpdate] = []

        def start(self, job, *, runtime_context=None) -> None:
            del job, runtime_context

        def cancel(self, job_id: str) -> None:
            del job_id

        def finish(self, job_id: str) -> None:
            del job_id

        def acknowledge(self, job_id: str) -> None:
            del job_id

        def acknowledge_item(self, job_id: str, *, event_seq: int | None) -> None:
            del job_id, event_seq

        def poll(self) -> tuple[ExecutionUpdate, ...]:
            pending = tuple(self.updates)
            self.updates.clear()
            return pending

    provider_catalog = build_default_provider_catalog()
    execution_service = SilentExecutionService()
    dispatcher = JobDispatcher(
        layout,
        config,
        registry,
        execution_service=execution_service,
        completion_tracker=CompletionTrackerService(config, provider_catalog, request_timeout_s=0.0),
        provider_catalog=provider_catalog,
        clock=lambda: now,
    )
    heartbeats = app.job_heartbeat

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=app.project_id,
            to_agent='codex',
            from_actor='claude',
            body='long running task',
            task_id='task-job-heartbeat',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    message = MessageStore(layout).list_all()[-1]
    job_id = receipt.jobs[0].job_id
    heartbeat_path = layout.heartbeat_subject_path('job_progress', job_id)

    started = dispatcher.tick()
    assert len(started) == 1
    assert started[0].job_id == job_id

    now = '2026-03-30T00:09:59Z'
    heartbeats.tick(dispatcher)
    assert ReplyStore(layout).list_message(message.message_id) == []
    assert not heartbeat_path.exists()

    for now in (
        '2026-03-30T00:10:00Z',
        '2026-03-30T00:20:00Z',
        '2026-03-30T00:30:00Z',
        '2026-03-30T00:40:00Z',
        '2026-03-30T00:50:00Z',
        '2026-03-30T01:00:00Z',
        '2026-03-30T01:10:00Z',
    ):
        assert dispatcher.poll_completions() == ()
        heartbeats.tick(dispatcher)
        assert dispatcher.get(job_id).status is JobStatus.RUNNING
        assert MessageStore(layout).list_all()[-1].message_state is MessageState.RUNNING
        assert ReplyStore(layout).list_message(message.message_id) == []
    assert json.loads(heartbeat_path.read_text(encoding='utf-8'))['notice_count'] == 7

    now = '2026-03-30T01:11:00Z'
    execution_service.updates.append(ExecutionUpdate(
        job_id=job_id,
        items=(),
        decision=replace(_decision(reply='final answer'), finished_at=now),
    ))
    assert [job.job_id for job in dispatcher.poll_completions()] == [job_id]
    heartbeats.tick(dispatcher)

    replies = ReplyStore(layout).list_message(message.message_id)
    assert len(replies) == 1
    assert replies[-1].terminal_status is ReplyTerminalStatus.COMPLETED
    assert replies[-1].reply == 'final answer'
    assert MessageStore(layout).list_all()[-1].message_state is MessageState.COMPLETED
    assert heartbeat_path.exists() is False


@pytest.mark.parametrize('tool_active', [False, True], ids=['silent', 'active-tool'])
def test_opt_in_heartbeat_timeout_defers_to_active_tool_evidence(tmp_path: Path, tool_active: bool) -> None:
    project_root = tmp_path / 'repo-job-heartbeat-timeout'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))

    class SilentExecutionService:
        def start(self, job, *, runtime_context=None) -> None:
            del job, runtime_context

        def cancel(self, job_id: str) -> None:
            del job_id

        def finish(self, job_id: str) -> None:
            del job_id

        def acknowledge(self, job_id: str) -> None:
            del job_id

        def acknowledge_item(self, job_id: str, *, event_seq: int | None) -> None:
            del job_id, event_seq

        def poll(self):
            return ()

    class StepClock:
        def __init__(self, *values: str) -> None:
            self._values = list(values)
            self._index = 0
            self._last = values[-1] if values else '2026-03-30T00:00:00Z'

        def __call__(self) -> str:
            if self._index < len(self._values):
                self._last = self._values[self._index]
                self._index += 1
            return self._last

    provider_catalog = build_default_provider_catalog()
    dispatcher = JobDispatcher(
        layout,
        config,
        registry,
        execution_service=SilentExecutionService(),
        completion_tracker=CompletionTrackerService(config, provider_catalog, request_timeout_s=0.0),
        provider_catalog=provider_catalog,
        clock=lambda: '2026-03-30T00:00:00Z',
    )
    heartbeats = JobHeartbeatService(
        layout,
        policy=HeartbeatPolicy(silence_start_after_s=600.0, repeat_interval_s=600.0),
        store=HeartbeatStateStore(layout),
        clock=StepClock(
            '2026-03-30T00:10:00Z',
            '2026-03-30T00:20:00Z',
            '2026-03-30T00:30:00Z',
        ),
        terminal_notice_count=3,
    )

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='long running task',
            task_id='task-job-heartbeat-timeout',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    message = MessageStore(layout).list_all()[-1]
    job_id = receipt.jobs[0].job_id
    heartbeat_path = layout.heartbeat_subject_path('job_progress', job_id)

    assert dispatcher.tick()[0].job_id == job_id
    if tool_active:
        snapshot = dispatcher.get_snapshot(job_id)
        assert snapshot is not None
        dispatcher._snapshot_writer.write_completion(
            job_id=job_id,
            agent_name=snapshot.agent_name,
            profile_family=snapshot.profile_family,
            state=replace(snapshot.state, tool_active=True),
            decision=snapshot.latest_decision,
            updated_at=snapshot.updated_at,
        )

    heartbeats.tick(dispatcher)
    heartbeats.tick(dispatcher)
    assert ReplyStore(layout).list_message(message.message_id) == []
    assert dispatcher.get(job_id).status is JobStatus.RUNNING

    heartbeats.tick(dispatcher)

    replies = ReplyStore(layout).list_message(message.message_id)
    if tool_active:
        assert replies == []
        assert dispatcher.get(job_id).status is JobStatus.RUNNING
        assert MessageStore(layout).list_all()[-1].message_state is MessageState.RUNNING
        assert json.loads(heartbeat_path.read_text(encoding='utf-8'))['notice_count'] == 3
        return

    assert len(replies) == 1
    assert replies[0].terminal_status is ReplyTerminalStatus.INCOMPLETE
    assert replies[0].diagnostics['reason'] == 'heartbeat_timeout'
    assert 'Task stopped after 3 no-progress heartbeat intervals' in replies[0].reply
    assert 'send a small communication test' in replies[0].reply
    assert dispatcher.get(job_id).status is JobStatus.INCOMPLETE
    assert MessageStore(layout).list_all()[-1].message_state is MessageState.INCOMPLETE
    assert heartbeat_path.exists() is False


def test_dispatcher_uses_late_visible_text_from_same_claude_message_fixture(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from provider_backends.claude.comm_runtime.parsing import structured_event
    from provider_execution import claude as claude_adapter_module
    # This fixture supplies a non-tmux backend and no on-disk pane binding.
    monkeypatch.setattr('provider_execution.draft_guard.resolve_job_target', lambda *args: None)

    project_root = tmp_path / 'repo-claude-late-final'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    session_path = tmp_path / 'claude-late-final.jsonl'
    fixture_path = (
        Path(__file__).parent
        / 'fixtures'
        / 'claude'
        / 'completion-thinking-end-turn-then-final.jsonl'
    )
    expected_final = (
        'Final review: all requested checks passed. No blocking issues remain.'
    )
    job_id = ''

    class FakeBackend:
        def send_text(self, pane_id: str, text: str) -> None:
            del pane_id, text

        def is_alive(self, pane_id: str) -> bool:
            return pane_id == '%2'

    class FakeSession:
        data = None
        claude_session_path = str(session_path)
        claude_projects_root = None
        work_dir = str(layout.workspace_path('claude'))

        def ensure_pane(self):
            return True, '%2'

    class FixtureReader:
        def __init__(self, *args, **kwargs) -> None:
            del args, kwargs
            raw = fixture_path.read_text(encoding='utf-8').replace(
                '__REQ_ID__',
                job_id,
            )
            self._events = []
            for line in raw.splitlines():
                event = structured_event(json.loads(line))
                if event is not None:
                    self._events.append(event)

        def set_preferred_session(self, selected_path) -> None:
            assert Path(selected_path) == session_path

        def capture_state(self):
            return {'session_path': str(session_path), 'index': 0}

        def try_get_entries(self, state):
            index = int(state.get('index', 0))
            if index >= len(self._events):
                return [], state
            return [self._events[index]], {
                **state,
                'session_path': str(session_path),
                'index': index + 1,
            }

    monkeypatch.setattr(
        claude_adapter_module,
        'load_project_session',
        lambda work_dir, instance=None: FakeSession(),
    )
    monkeypatch.setattr(
        claude_adapter_module,
        'get_backend_for_session',
        lambda data: FakeBackend(),
    )
    monkeypatch.setattr(claude_adapter_module, 'ClaudeLogReader', FixtureReader)

    execution_service = ExecutionService(
        build_default_execution_registry(),
        clock=lambda: '2026-07-28T00:49:00Z',
    )
    provider_catalog = build_default_provider_catalog()
    dispatcher = JobDispatcher(
        layout,
        config,
        registry,
        execution_service=execution_service,
        completion_tracker=CompletionTrackerService(config, provider_catalog),
        provider_catalog=provider_catalog,
        clock=lambda: '2026-07-28T00:49:00Z',
    )

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='review the requested changes',
            task_id='task-claude-late-final',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
            route_options={'artifact_reply': True},
        )
    )
    message = MessageStore(layout).list_all()[-1]
    job_id = receipt.jobs[0].job_id

    assert dispatcher.tick()[0].job_id == job_id
    completed = dispatcher.poll_completions()

    assert [job.job_id for job in completed] == [job_id]
    terminal_job = dispatcher.get(job_id)
    assert terminal_job is not None
    assert terminal_job.status is JobStatus.COMPLETED
    replies = ReplyStore(layout).list_message(message.message_id)
    assert len(replies) == 1
    terminal = dict(terminal_job.terminal_decision or {})
    artifact = dict(terminal['diagnostics']['reply_artifact'])
    assert replies[0].reply_artifact == artifact
    artifact_text = Path(str(artifact['path'])).read_text(encoding='utf-8')
    assert artifact_text == expected_final
    assert 'Let me read' not in artifact_text
    assert 'Let me verify' not in artifact_text

    assert dispatcher.poll_completions() == ()
    assert len(ReplyStore(layout).list_message(message.message_id)) == 1
    assert dispatcher.trace(job_id)['reply_count'] == 1


def test_dispatcher_delivers_failed_reply_to_sender_when_claude_hits_anchored_api_error(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from provider_execution import claude as claude_adapter_module
    # This fixture supplies a non-tmux backend and no on-disk pane binding.
    monkeypatch.setattr('provider_execution.draft_guard.resolve_job_target', lambda *args: None)

    project_root = tmp_path / 'repo-claude-anchored-api-error'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))

    class FakeBackend:
        def send_text(self, pane_id: str, text: str) -> None:
            del pane_id, text

        def is_alive(self, pane_id: str) -> bool:
            return pane_id == '%2'

    class FakeSession:
        data = {}
        claude_session_path = str(tmp_path / 'claude-session.jsonl')
        claude_projects_root = None
        work_dir = str(layout.workspace_path('claude'))

        def ensure_pane(self):
            return True, '%2'

    class FakeReader:
        def __init__(self, *args, **kwargs) -> None:
            del args, kwargs
            self._events = [
                {
                    'role': 'user',
                    'text': f'CCB_REQ_ID: {job_id}',
                    'entry_type': 'user',
                },
                {
                    'role': 'system',
                    'text': '',
                    'entry_type': 'system',
                    'subtype': 'api_error',
                    'entry': {
                        'type': 'system',
                        'subtype': 'api_error',
                        'timestamp': '2026-03-30T00:00:02Z',
                        'retryAttempt': 3,
                        'maxRetries': 3,
                        'cause': {
                            'code': 'Unauthorized',
                            'path': 'https://api.anthropic.com/v1/messages',
                        },
                    },
                },
            ]

        def set_preferred_session(self, session_path) -> None:
            del session_path

        def capture_state(self):
            return {'session_path': str(tmp_path / 'claude-session.jsonl'), 'offset': 0}

        def try_get_entries(self, state):
            index = int(state.get('index', 0))
            if index >= len(self._events):
                return [], state
            return [self._events[index]], {**state, 'index': index + 1}

    monkeypatch.setattr(claude_adapter_module, 'load_project_session', lambda work_dir, instance=None: FakeSession())
    monkeypatch.setattr(claude_adapter_module, 'get_backend_for_session', lambda data: FakeBackend())
    monkeypatch.setattr(claude_adapter_module, 'ClaudeLogReader', FakeReader)

    execution_service = ExecutionService(build_default_execution_registry(), clock=lambda: '2026-03-30T00:00:00Z')
    dispatcher = JobDispatcher(
        layout,
        config,
        registry,
        execution_service=execution_service,
        clock=lambda: '2026-03-30T00:00:00Z',
    )

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='please handle this',
            task_id='task-claude-auth-fail',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    message = MessageStore(layout).list_all()[-1]
    job_id = receipt.jobs[0].job_id

    started = dispatcher.tick()
    assert len(started) == 1
    assert started[0].job_id == job_id
    completed = dispatcher.poll_completions()
    assert len(completed) == 1
    assert completed[0].job_id == job_id

    codex_inbox = dispatcher.inbox('codex')
    assert codex_inbox['item_count'] == 1
    assert codex_inbox['head']['event_type'] == 'task_reply'

    latest_attempts = {record.attempt_id: record for record in AttemptStore(layout).list_message(message.message_id)}
    assert len(latest_attempts) == 1
    assert {attempt.retry_index for attempt in latest_attempts.values()} == {0}
    assert {attempt.attempt_state for attempt in latest_attempts.values()} == {AttemptState.FAILED}

    replies = ReplyStore(layout).list_message(message.message_id)
    assert len(replies) == 1
    assert replies[0].terminal_status is ReplyTerminalStatus.FAILED
    assert 'failed after 3 attempts' not in replies[0].reply
    assert 'authentication/login error' in replies[0].reply
    assert 'error_code=Unauthorized' in replies[0].reply

    ack = dispatcher.ack_reply('codex')
    assert ack['reply_terminal_status'] == 'failed'
    assert 'authentication/login error' in ack['reply']


def test_dispatcher_does_not_auto_retry_nonretryable_quota_api_failures(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-no-auto-retry-api-quota'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='quota failures should not retry',
            task_id='task-no-auto-retry-api-quota',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    message = MessageStore(layout).list_all()[-1]
    job_id = receipt.jobs[0].job_id

    dispatcher.tick()
    dispatcher.complete(
        job_id,
        _failed_decision(
            diagnostics={
                'error_type': 'provider_api_error',
                'error_code': 'InsufficientQuota',
            }
        ),
    )

    claude_inbox = dispatcher.inbox('claude')
    assert claude_inbox['item_count'] == 1
    assert claude_inbox['head']['event_type'] == 'task_reply'

    latest_attempts = {record.attempt_id: record for record in AttemptStore(layout).list_message(message.message_id)}
    assert len(latest_attempts) == 1
    only_attempt = next(iter(latest_attempts.values()))
    assert only_attempt.retry_index == 0
    assert only_attempt.attempt_state is AttemptState.FAILED

    replies = ReplyStore(layout).list_message(message.message_id)
    assert len(replies) == 1
    assert replies[0].terminal_status is ReplyTerminalStatus.FAILED
    assert 'failed after 3 attempts' not in replies[0].reply
    assert 'quota/billing error' in replies[0].reply
    assert 'error_code=InsufficientQuota' in replies[0].reply
    assert 'ccb screen codex' in replies[0].reply
    assert f'ccb trace {job_id}' in replies[0].reply
    assert replies[0].reply.count('[CCB caller inspection]') == 1

    ack = dispatcher.ack_reply('claude')
    assert ack['reply_terminal_status'] == 'failed'
    assert 'quota/billing error' in ack['reply']


def test_dispatcher_does_not_auto_retry_gemini_hook_login_failures(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-no-auto-retry-gemini-login'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    base_config = _provider_config('codex', 'claude', 'gemini')
    config = ProjectConfig(
        version=base_config.version,
        default_agents=base_config.default_agents,
        agents={
            **base_config.agents,
            'gemini': AgentSpec(
                name='gemini',
                provider='gemini',
                target='.',
                workspace_mode=WorkspaceMode.GIT_WORKTREE,
                workspace_root=None,
                runtime_mode=RuntimeMode.PANE_BACKED,
                restore_default=RestoreMode.AUTO,
                permission_default=PermissionMode.MANUAL,
                queue_policy=QueuePolicy.SERIAL_PER_AGENT,
            ),
        },
        cmd_enabled=base_config.cmd_enabled,
    )
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('gemini', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    failure_text = (
        'Code Assist login required.\n'
        'Attempting to open authentication page in your browser.'
    )

    class FakeExecutionService:
        def __init__(self) -> None:
            self._job = None
            self._emitted = False

        def start(self, job, *, runtime_context=None) -> None:
            del runtime_context
            self._job = job
            self._emitted = False

        def cancel(self, job_id: str) -> None:
            del job_id

        def finish(self, job_id: str) -> None:
            del job_id

        def acknowledge(self, job_id: str) -> None:
            del job_id

        def acknowledge_item(self, job_id: str, *, event_seq: int | None) -> None:
            del job_id, event_seq

        def poll(self):
            if self._job is None or self._emitted:
                return ()
            self._emitted = True
            return (
                ExecutionUpdate(
                    job_id=self._job.job_id,
                    items=(
                        CompletionItem(
                            kind=CompletionItemKind.ASSISTANT_FINAL,
                            timestamp='2026-03-30T00:00:02Z',
                            cursor=CompletionCursor(
                                source_kind=CompletionSourceKind.SESSION_SNAPSHOT,
                                event_seq=1,
                                updated_at='2026-03-30T00:00:02Z',
                            ),
                            provider='gemini',
                            agent_name='gemini',
                            req_id=self._job.job_id,
                            payload={
                                'reply': failure_text,
                                'text': failure_text,
                                'status': 'failed',
                                'completion_source': 'hook_artifact',
                                'hook_event_name': 'AfterAgent',
                                'error_type': 'provider_api_error',
                                'error_code': 'LoginRequired',
                                'error_message': failure_text,
                            },
                        ),
                    ),
                    decision=CompletionDecision(
                        terminal=True,
                        status=CompletionStatus.FAILED,
                        reason='api_error',
                        confidence=CompletionConfidence.EXACT,
                        reply=failure_text,
                        anchor_seen=False,
                        reply_started=True,
                        reply_stable=True,
                        provider_turn_ref='gemini-session-id',
                        source_cursor=CompletionCursor(
                            source_kind=CompletionSourceKind.SESSION_SNAPSHOT,
                            event_seq=1,
                            updated_at='2026-03-30T00:00:02Z',
                        ),
                        finished_at='2026-03-30T00:00:02Z',
                        diagnostics={
                            'completion_source': 'hook_artifact',
                            'hook_event_name': 'AfterAgent',
                            'error_type': 'provider_api_error',
                            'error_code': 'LoginRequired',
                            'error_message': failure_text,
                        },
                    ),
                ),
            )

    dispatcher = JobDispatcher(
        layout,
        config,
        registry,
        execution_service=FakeExecutionService(),
        clock=lambda: '2026-03-30T00:00:00Z',
    )

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='gemini',
            from_actor='claude',
            body='gemini login failures should not retry',
            task_id='task-no-auto-retry-gemini-login',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    message = MessageStore(layout).list_all()[-1]
    job_id = receipt.jobs[0].job_id

    started = dispatcher.tick()
    assert len(started) == 1
    assert started[0].job_id == job_id

    completed = dispatcher.poll_completions()
    assert len(completed) == 1
    assert completed[0].job_id == job_id

    claude_inbox = dispatcher.inbox('claude')
    assert claude_inbox['item_count'] == 1
    assert claude_inbox['head']['event_type'] == 'task_reply'

    latest_attempts = {record.attempt_id: record for record in AttemptStore(layout).list_message(message.message_id)}
    assert len(latest_attempts) == 1
    only_attempt = next(iter(latest_attempts.values()))
    assert only_attempt.retry_index == 0
    assert only_attempt.attempt_state is AttemptState.FAILED

    replies = ReplyStore(layout).list_message(message.message_id)
    assert len(replies) == 1
    assert replies[0].terminal_status is ReplyTerminalStatus.FAILED
    assert 'failed after 3 attempts' not in replies[0].reply
    assert 'authentication/login error' in replies[0].reply
    assert 'LoginRequired' in replies[0].reply

    ack = dispatcher.ack_reply('claude')
    assert ack['reply_terminal_status'] == 'failed'
    assert 'authentication/login error' in ack['reply']


def test_dispatcher_does_not_auto_retry_codex_abort_login_failures_from_tracker(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-no-auto-retry-codex-login'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))

    class FakeExecutionService:
        def __init__(self) -> None:
            self._job = None
            self._emitted = False

        def start(self, job, *, runtime_context=None) -> None:
            del runtime_context
            self._job = job
            self._emitted = False

        def cancel(self, job_id: str) -> None:
            del job_id

        def finish(self, job_id: str) -> None:
            del job_id

        def acknowledge(self, job_id: str) -> None:
            del job_id

        def acknowledge_item(self, job_id: str, *, event_seq: int | None) -> None:
            del job_id, event_seq

        def poll(self):
            if self._job is None or self._emitted:
                return ()
            self._emitted = True
            return (
                ExecutionUpdate(
                    job_id=self._job.job_id,
                    items=(
                        CompletionItem(
                            kind=CompletionItemKind.TURN_ABORTED,
                            timestamp='2026-03-30T00:00:02Z',
                            cursor=CompletionCursor(
                                source_kind=CompletionSourceKind.PROTOCOL_EVENT_STREAM,
                                event_seq=1,
                                updated_at='2026-03-30T00:00:02Z',
                            ),
                            provider='codex',
                            agent_name='codex',
                            req_id=self._job.job_id,
                            payload={
                                'reason': 'turn_aborted',
                                'status': 'failed',
                                'text': 'Login required. Please run codex login.',
                                'error_message': 'Login required. Please run codex login.',
                            },
                        ),
                    ),
                    decision=None,
                ),
            )

    provider_catalog = build_default_provider_catalog()
    dispatcher = JobDispatcher(
        layout,
        config,
        registry,
        execution_service=FakeExecutionService(),
        completion_tracker=CompletionTrackerService(config, provider_catalog),
        provider_catalog=provider_catalog,
        clock=lambda: '2026-03-30T00:00:00Z',
    )

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='codex login failures should not retry',
            task_id='task-no-auto-retry-codex-login',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    message = MessageStore(layout).list_all()[-1]
    job_id = receipt.jobs[0].job_id

    started = dispatcher.tick()
    assert len(started) == 1
    assert started[0].job_id == job_id

    completed = dispatcher.poll_completions()
    assert len(completed) == 1
    assert completed[0].job_id == job_id

    claude_inbox = dispatcher.inbox('claude')
    assert claude_inbox['item_count'] == 1
    assert claude_inbox['head']['event_type'] == 'task_reply'

    latest_attempts = {record.attempt_id: record for record in AttemptStore(layout).list_message(message.message_id)}
    assert len(latest_attempts) == 1
    only_attempt = next(iter(latest_attempts.values()))
    assert only_attempt.retry_index == 0
    assert only_attempt.attempt_state is AttemptState.FAILED

    replies = ReplyStore(layout).list_message(message.message_id)
    assert len(replies) == 1
    assert replies[0].terminal_status is ReplyTerminalStatus.FAILED
    assert 'failed after 3 attempts' not in replies[0].reply
    assert 'authentication/login error' in replies[0].reply
    assert 'run codex login' in replies[0].reply.lower()

    ack = dispatcher.ack_reply('claude')
    assert ack['reply_terminal_status'] == 'failed'
    assert 'authentication/login error' in ack['reply']


def test_dispatcher_does_not_auto_retry_non_retryable_runtime_failures(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-no-auto-retry-runtime'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = ProjectConfig(
        version=2,
        default_agents=('opencode', 'claude'),
        agents={
            'opencode': AgentSpec(
                name='opencode',
                provider='opencode',
                target='.',
                workspace_mode=WorkspaceMode.GIT_WORKTREE,
                workspace_root=None,
                runtime_mode=RuntimeMode.PANE_BACKED,
                restore_default=RestoreMode.AUTO,
                permission_default=PermissionMode.MANUAL,
                queue_policy=QueuePolicy.SERIAL_PER_AGENT,
            ),
            'claude': AgentSpec(
                name='claude',
                provider='claude',
                target='.',
                workspace_mode=WorkspaceMode.GIT_WORKTREE,
                workspace_root=None,
                runtime_mode=RuntimeMode.PANE_BACKED,
                restore_default=RestoreMode.AUTO,
                permission_default=PermissionMode.MANUAL,
                queue_policy=QueuePolicy.SERIAL_PER_AGENT,
            ),
        },
        cmd_enabled=False,
    )
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('opencode', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='opencode',
            from_actor='claude',
            body='pane dead should not retry',
            task_id='task-no-auto-retry-runtime',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    message = MessageStore(layout).list_all()[-1]
    job_id = receipt.jobs[0].job_id

    dispatcher.tick()
    dispatcher.complete(job_id, _failed_decision(reason='pane_dead'))

    claude_inbox = dispatcher.inbox('claude')
    assert claude_inbox['item_count'] == 1
    assert claude_inbox['head']['event_type'] == 'task_reply'

    latest_attempts = {}
    for record in AttemptStore(layout).list_message(message.message_id):
        latest_attempts[record.attempt_id] = record
    assert len(latest_attempts) == 1
    only_attempt = next(iter(latest_attempts.values()))
    assert only_attempt.retry_index == 0
    assert only_attempt.attempt_state is AttemptState.FAILED

    replies = ReplyStore(layout).list_message(message.message_id)
    assert len(replies) == 1
    assert 'failed after 3 attempts' not in replies[0].reply


def test_dispatcher_tick_keeps_degraded_agent_queued_until_recovered(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-degraded-queue'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    degraded_runtime = replace(
        _runtime('codex', project_id=ctx.project_id, layout=layout, pid=101),
        state=AgentState.DEGRADED,
        health='pane-dead',
        runtime_ref=None,
        session_ref=None,
    )
    registry.upsert(degraded_runtime)
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='hello',
            task_id='task-degraded-queue',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    job_id = receipt.jobs[0].job_id

    assert dispatcher.tick() == ()
    accepted = dispatcher.get(job_id)
    assert accepted is not None
    assert accepted.status.value == 'accepted'

    recovered_runtime = replace(
        degraded_runtime,
        state=AgentState.IDLE,
        health='healthy',
        runtime_ref='tmux:%1',
        session_ref='/tmp/codex-session.json',
    )
    registry.upsert_authority(recovered_runtime)
    dispatcher.reconcile_runtime_views()

    started = dispatcher.tick()
    assert len(started) == 1
    assert started[0].job_id == job_id


def test_dispatcher_tick_does_not_retry_provider_auth_blocked_agent(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-provider-auth-blocked-queue'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    blocked_runtime = replace(
        _runtime('codex', project_id=ctx.project_id, layout=layout, pid=101),
        state=AgentState.DEGRADED,
        health='provider-auth-revoked',
        reconcile_state='blocked',
        restart_count=1,
        last_failure_reason='run `codex login` before remounting',
    )
    registry.upsert(blocked_runtime)

    class _UnexpectedRuntimeService:
        def patch_runtime_state(self, runtime, **updates):
            return runtime

        def refresh_provider_binding(self, agent_name: str, *, recover: bool = False):
            raise AssertionError(f'blocked runtime must not refresh: {agent_name}:{recover}')

    dispatcher = JobDispatcher(
        layout,
        config,
        registry,
        runtime_service=_UnexpectedRuntimeService(),
        clock=lambda: '2026-03-30T00:00:00Z',
    )
    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='wait for login',
            task_id='task-provider-auth-blocked',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    job_id = receipt.jobs[0].job_id

    assert dispatcher.tick() == ()
    accepted = dispatcher.get(job_id)
    assert accepted is not None
    assert accepted.status.value == 'accepted'
    unchanged = registry.get('codex')
    assert unchanged is not None
    assert unchanged.health == 'provider-auth-revoked'
    assert unchanged.restart_count == 1


def test_dispatcher_tick_keeps_recoverable_agent_queued_without_runtime_service(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-degraded-recovery-start'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    degraded_runtime = replace(
        _runtime('codex', project_id=ctx.project_id, layout=layout, pid=101),
        state=AgentState.DEGRADED,
        health='pane-dead',
        runtime_ref=None,
        session_ref=None,
    )
    registry.upsert(degraded_runtime)

    started_jobs: list[tuple[str, str | None]] = []

    class FakeExecutionService:
        def start(self, job, *, runtime_context=None) -> None:
            started_jobs.append((job.job_id, runtime_context.runtime_health if runtime_context is not None else None))

    dispatcher = JobDispatcher(
        layout,
        config,
        registry,
        execution_service=FakeExecutionService(),
        clock=lambda: '2026-03-30T00:00:00Z',
    )

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='recover if possible',
            task_id='task-degraded-recovery-start',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    job_id = receipt.jobs[0].job_id

    started = dispatcher.tick()
    assert started == ()
    accepted = dispatcher.get(job_id)
    assert accepted is not None
    assert accepted.status.value == 'accepted'
    assert started_jobs == []


def test_dispatcher_tick_uses_mailbox_claimable_requests_as_start_source(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-mailbox-source'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='hello',
            task_id='task-mailbox-source',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    job_id = receipt.jobs[0].job_id
    attempt = AttemptStore(layout).get_latest_by_job_id(job_id)
    assert attempt is not None
    inbox_store = InboundEventStore(layout)
    inbound = inbox_store.get_latest_for_attempt('codex', attempt.attempt_id)
    assert inbound is not None

    inbox_store.append(
        InboundEventRecord(
            inbound_event_id=inbound.inbound_event_id,
            agent_name=inbound.agent_name,
            event_type=inbound.event_type,
            message_id=inbound.message_id,
            attempt_id=inbound.attempt_id,
            payload_ref=inbound.payload_ref,
            priority=inbound.priority,
            status=InboundEventStatus.ABANDONED,
            created_at=inbound.created_at,
            started_at=inbound.started_at,
            finished_at='2026-03-30T00:00:01Z',
        )
    )

    started = dispatcher.tick()

    assert started == ()
    current = dispatcher.get(job_id)
    assert current is not None
    assert current.status.value == 'accepted'


def test_dispatcher_does_not_start_task_request_behind_pending_reply_head(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-mailbox-head-block'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    reply_receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='hello from claude',
            task_id='task-reply-head',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    reply_job_id = reply_receipt.jobs[0].job_id
    dispatcher.tick()
    dispatcher.complete(reply_job_id, _decision(reply='reply for claude'))

    blocked_receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='user',
            body='should stay queued',
            task_id='task-behind-reply',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    blocked_job_id = blocked_receipt.jobs[0].job_id

    started = dispatcher.tick()

    assert len(started) == 1
    assert started[0].request.message_type == 'reply_delivery'
    current = dispatcher.get(blocked_job_id)
    assert current is not None
    assert current.status.value == 'accepted'

    queue = dispatcher.queue('claude', detail=True)
    agent = queue['agent']
    assert agent['queue_depth'] == 2
    assert agent['queued_events'][0]['event_type'] == 'task_reply'
    assert agent['queued_events'][1]['job_id'] == blocked_job_id


def test_dispatcher_inbox_exposes_head_reply_body_and_ack_drains_mailbox(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-inbox-ack'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='hello inbox',
            task_id='task-inbox',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    job_id = receipt.jobs[0].job_id
    dispatcher.tick()
    dispatcher.complete(job_id, _decision(reply='done for inbox'))

    inbox = dispatcher.inbox('claude')

    assert inbox['target'] == 'claude'
    assert inbox['item_count'] == 1
    assert inbox['head']['event_type'] == 'task_reply'
    assert inbox['head']['reply'] == 'done for inbox'
    assert inbox['items'] == []

    inbox_detail = dispatcher.inbox('claude', detail=True)
    assert inbox_detail['items'][0]['reply_preview'] == 'done for inbox'

    acked = dispatcher.ack_reply('claude')

    assert acked['acknowledged_inbound_event_id'] == inbox['head']['inbound_event_id']
    assert acked['reply'] == 'done for inbox'
    queue = dispatcher.queue('claude', detail=True)
    assert queue['agent']['mailbox_state'] == 'idle'
    assert queue['agent']['queue_depth'] == 0
    assert queue['agent']['pending_reply_count'] == 0


def test_dispatcher_ack_reply_unblocks_next_task_request_after_tick(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-ack-unblock'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    reply_receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='reply first',
            task_id='task-reply-first',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    reply_job_id = reply_receipt.jobs[0].job_id
    dispatcher.tick()
    dispatcher.complete(reply_job_id, _decision(reply='reply for claude'))

    blocked_receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='user',
            body='run after ack',
            task_id='task-run-after-ack',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    blocked_job_id = blocked_receipt.jobs[0].job_id

    dispatcher.ack_reply('claude')
    started = dispatcher.tick()

    assert len(started) == 1
    assert started[0].job_id == blocked_job_id
    queue = dispatcher.queue('claude', detail=True)
    assert queue['agent']['mailbox_state'] == 'delivering'
    assert queue['agent']['active']['job_id'] == blocked_job_id


def test_dispatcher_ack_clears_terminal_task_request_head(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-ack-terminal-task-request'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='user',
            body='stale task request',
            task_id='task-stale-request',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    job_id = receipt.jobs[0].job_id
    dispatcher.tick()
    attempt = dispatcher._message_bureau._attempt_store.get_latest_by_job_id(job_id)
    assert attempt is not None
    dispatcher._message_bureau._attempt_store.append(
        replace(attempt, attempt_state=AttemptState.INCOMPLETE, updated_at='2026-03-30T00:00:05Z')
    )

    acked = dispatcher.ack_reply('claude')

    assert acked['acknowledged_event_type'] == 'task_request'
    assert acked['attempt_state'] == 'incomplete'
    assert acked['job_id'] == job_id
    queue = dispatcher.queue('claude', detail=True)
    assert queue['agent']['mailbox_state'] == 'idle'
    assert queue['agent']['queue_depth'] == 0
    assert queue['agent']['active_inbound_event_id'] is None
    latest = InboundEventStore(layout).get_latest_for_attempt('claude', attempt.attempt_id)
    assert latest is not None
    assert latest.status is InboundEventStatus.CONSUMED


def test_dispatcher_queue_summary_discards_stale_terminal_task_request_head(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-discard-terminal-task-request'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='user',
            body='auto discard stale request',
            task_id='task-auto-discard',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    job_id = receipt.jobs[0].job_id
    dispatcher.tick()
    attempt = dispatcher._message_bureau._attempt_store.get_latest_by_job_id(job_id)
    assert attempt is not None
    dispatcher._message_bureau._attempt_store.append(
        replace(attempt, attempt_state=AttemptState.INCOMPLETE, updated_at='2026-03-30T00:00:05Z')
    )

    queue = dispatcher.queue('claude', detail=True)

    assert queue['agent']['mailbox_state'] == 'idle'
    assert queue['agent']['queue_depth'] == 0
    assert queue['agent']['active_inbound_event_id'] is None
    latest = InboundEventStore(layout).get_latest_for_attempt('claude', attempt.attempt_id)
    assert latest is not None
    assert latest.status is InboundEventStatus.ABANDONED


def test_dispatcher_pending_reply_on_one_agent_does_not_block_other_agent_start(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-multi-agent-mailbox-isolation'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    reply_receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='question for codex',
            task_id='task-mailbox-isolation-reply',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    reply_job_id = reply_receipt.jobs[0].job_id
    dispatcher.tick()
    dispatcher.complete(reply_job_id, _decision(reply='reply for claude'))

    blocked_receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='user',
            body='should stay queued behind mailbox head',
            task_id='task-mailbox-isolation-blocked',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    blocked_job_id = blocked_receipt.jobs[0].job_id
    codex_receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='user',
            body='codex should still run',
            task_id='task-mailbox-isolation-codex',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    codex_job_id = codex_receipt.jobs[0].job_id

    started = dispatcher.tick()

    started_ids = {job.job_id for job in started}
    assert codex_job_id in started_ids
    assert any(job.request.message_type == 'reply_delivery' and job.agent_name == 'claude' for job in started)
    blocked_state = dispatcher.get(blocked_job_id)
    codex_state = dispatcher.get(codex_job_id)
    assert blocked_state is not None and blocked_state.status.value == 'accepted'
    assert codex_state is not None and codex_state.status.value == 'running'

    claude_queue = dispatcher.queue('claude', detail=True)
    assert claude_queue['agent']['queue_depth'] == 2
    assert claude_queue['agent']['queued_events'][0]['event_type'] == 'task_reply'
    assert claude_queue['agent']['queued_events'][1]['job_id'] == blocked_job_id


def test_dispatcher_tick_promotes_head_reply_into_tracked_delivery_before_queued_requests(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-reply-delivery-order'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    reply_receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='question for codex',
            task_id='task-reply-order',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    reply_job_id = reply_receipt.jobs[0].job_id
    dispatcher.tick()
    dispatcher.complete(reply_job_id, _decision(reply='reply for claude'))

    queued_receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='user',
            body='real work queued behind reply',
            task_id='task-behind-reply',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    queued_job_id = queued_receipt.jobs[0].job_id

    started = dispatcher.tick()

    assert len(started) == 1
    delivery_job = started[0]
    assert delivery_job.job_id != queued_job_id
    assert delivery_job.request.message_type == 'reply_delivery'
    assert delivery_job.provider_options['no_wrap'] is True
    assert delivery_job.request.body.startswith('CCB_REPLY from=codex ')
    assert 'status=completed' in delivery_job.request.body
    assert 'reply for claude' in delivery_job.request.body
    assert dispatcher.get(queued_job_id).status.value == 'accepted'

    inbox = dispatcher.inbox('claude')
    assert inbox['head']['event_type'] == 'task_reply'
    head_record = InboundEventStore(layout).get_latest('claude', inbox['head']['inbound_event_id'])
    assert head_record is not None
    assert delivery_job_id_from_payload(head_record.payload_ref) == delivery_job.job_id
    mailbox = MailboxStore(layout).load('claude')
    assert mailbox is not None
    assert mailbox.summary_source == 'transition-claim'
    assert mailbox.head_status == 'delivering'
    assert delivery_job_id_from_payload(mailbox.head_payload_ref) == delivery_job.job_id

    dispatcher.complete(delivery_job.job_id, _decision(reply='reply delivered'))

    queue_after = dispatcher.queue('claude', detail=True)
    assert queue_after['agent']['mailbox_state'] == 'blocked'
    assert queue_after['agent']['queue_depth'] == 1
    assert queue_after['agent']['queued_events'][0]['event_type'] == 'task_request'

    started_after = dispatcher.tick()
    assert len(started_after) == 1
    assert started_after[0].job_id == queued_job_id


def test_dispatcher_failed_reply_delivery_after_acceptance_consumes_head(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-reply-delivery-failure-accepted'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    reply_receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='question for codex',
            task_id='task-reply-failure-accepted',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    reply_job_id = reply_receipt.jobs[0].job_id
    dispatcher.tick()
    dispatcher.complete(reply_job_id, _decision(reply='reply that reached processing'))

    started = dispatcher.tick()
    assert len(started) == 1
    delivery_job = started[0]
    assert delivery_job.request.message_type == 'reply_delivery'

    # The delivered prompt was accepted into a processing turn (anchor seen);
    # a later failure must not redeliver the same result.
    dispatcher.complete(
        delivery_job.job_id,
        CompletionDecision(
            terminal=True,
            status=CompletionStatus.FAILED,
            reason='runtime_error',
            confidence=CompletionConfidence.DEGRADED,
            reply='',
            anchor_seen=True,
            reply_started=False,
            reply_stable=False,
            provider_turn_ref='turn-reply-delivery-failed',
            source_cursor=None,
            finished_at='2026-03-30T00:00:10Z',
            diagnostics={'error_type': 'runtime_error'},
        ),
    )

    inbox = dispatcher.inbox('claude')
    assert inbox['item_count'] == 0
    assert inbox['head'] is None
    latest_by_event = {}
    for record in InboundEventStore(layout).list_agent('claude'):
        if record.event_type.value == 'task_reply':
            latest_by_event[record.inbound_event_id] = record
    assert latest_by_event
    assert all(record.status.value == 'consumed' for record in latest_by_event.values())


def test_dispatcher_pre_acceptance_reply_delivery_failure_requeues_bounded(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-reply-delivery-failure-pre-acceptance'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    reply_receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='question for codex',
            task_id='task-reply-failure-pre-acceptance',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    reply_job_id = reply_receipt.jobs[0].job_id
    dispatcher.tick()
    dispatcher.complete(reply_job_id, _decision(reply='reply queued behind transport'))

    # Repeated pre-acceptance transport failures: requeue is bounded, then the
    # reply is abandoned with attributable diagnostics instead of occupying
    # the mailbox head forever.
    terminal_statuses = []
    for _ in range(4):
        started = dispatcher.tick()
        delivery_jobs = [job for job in started if job.request.message_type == 'reply_delivery']
        assert len(delivery_jobs) == 1
        dispatcher.complete(
            delivery_jobs[0].job_id,
            CompletionDecision(
                terminal=True,
                status=CompletionStatus.FAILED,
                reason='reply_delivery_transport_unavailable',
                confidence=CompletionConfidence.DEGRADED,
                reply='',
                anchor_seen=False,
                reply_started=False,
                reply_stable=False,
                provider_turn_ref='turn-transport-unavailable',
                source_cursor=None,
                finished_at='2026-03-30T00:00:10Z',
                diagnostics={'error_type': 'transport_error'},
            ),
        )
        terminal_statuses.append(dispatcher.get(delivery_jobs[0].job_id).status.value)

    inbox = dispatcher.inbox('claude')
    assert inbox['item_count'] == 0
    latest_by_event = {}
    for record in InboundEventStore(layout).list_agent('claude'):
        if record.event_type.value == 'task_reply':
            latest_by_event[record.inbound_event_id] = record
    assert latest_by_event
    assert all(record.status.value == 'consumed' for record in latest_by_event.values())


def test_confirmed_empty_codex_reply_delivery_consumes_head_without_requeue(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-confirmed-empty-codex-reply-delivery'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-07-15T00:00:00Z')

    receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='codex',
            body='question for claude',
            task_id='task-confirmed-empty-codex-reply-delivery',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    dispatcher.tick()
    dispatcher.complete(receipt.jobs[0].job_id, _decision(reply='reply for codex'))

    delivery_job = dispatcher.tick()[0]
    assert delivery_job.request.message_type == 'reply_delivery'
    submission = ProviderSubmission(
        job_id=delivery_job.job_id,
        agent_name='codex',
        provider='codex',
        accepted_at='2026-07-15T00:00:00Z',
        ready_at='2026-07-15T00:00:00Z',
        source_kind=CompletionSourceKind.PROTOCOL_EVENT_STREAM,
        reply='',
        runtime_state={
            'mode': 'active',
            'reply_delivery_complete_on_dispatch': True,
            'delivery_state': 'accepted',
            'anchor_seen': True,
        },
    )
    decision = CompletionDecision(
        terminal=True,
        status=CompletionStatus.COMPLETED,
        reason='reply_delivery_sent',
        confidence=CompletionConfidence.OBSERVED,
        reply='',
        anchor_seen=True,
        reply_started=False,
        reply_stable=True,
        provider_turn_ref=delivery_job.job_id,
        source_cursor=None,
        finished_at='2026-07-15T00:00:01Z',
        diagnostics={'reply_delivery': True, 'delivery_status': 'accepted'},
    )

    validated = _validate_provider_completion_decision(submission, decision)
    dispatcher.complete(delivery_job.job_id, validated)

    assert validated.status is CompletionStatus.COMPLETED
    assert dispatcher.inbox('codex')['item_count'] == 0
    assert not any(job.request.message_type == 'reply_delivery' for job in dispatcher.tick())


def test_dispatcher_ack_rejects_reply_after_auto_delivery_is_scheduled(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-reply-delivery-ack-reject'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    dispatcher = JobDispatcher(layout, config, registry, clock=lambda: '2026-03-30T00:00:00Z')

    reply_receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='question for codex',
            task_id='task-reply-ack-reject',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    reply_job_id = reply_receipt.jobs[0].job_id
    dispatcher.tick()
    dispatcher.complete(reply_job_id, _decision(reply='reply for claude'))

    inbound_event_id = dispatcher.inbox('claude')['head']['inbound_event_id']
    started = dispatcher.tick()
    delivery_job = next(job for job in started if job.request.message_type == 'reply_delivery')

    with pytest.raises(ValueError, match='automatic reply delivery has been scheduled') as exc_info:
        dispatcher.ack_reply('claude')
    message = str(exc_info.value)
    assert inbound_event_id in message
    assert reply_job_id in message
    assert delivery_job.job_id in message


def test_dispatcher_reply_delivery_without_flag_waits_for_provider_turn_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root = tmp_path / 'repo-reply-delivery-turn-end'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    execution_service = ActiveReplyDeliveryExecutionService()
    clock = {'now': '2026-03-30T00:00:00Z'}
    dispatcher = JobDispatcher(
        layout,
        config,
        registry,
        execution_service=execution_service,
        clock=lambda: clock['now'],
    )
    monkeypatch.setenv('CCB_REPLY_DELIVERY_NO_EVIDENCE_TIMEOUT_S', '60')

    reply_receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='question for codex',
            task_id='task-reply-turn-end',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    reply_job_id = reply_receipt.jobs[0].job_id
    dispatcher.tick()
    dispatcher.complete(reply_job_id, _decision(reply='reply for claude'))

    queued_receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='claude',
            from_actor='user',
            body='real work queued behind reply',
            task_id='task-behind-reply-turn-end',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    queued_job_id = queued_receipt.jobs[0].job_id

    started = dispatcher.tick()

    # A missing delivery flag does not imply missing provider turn tracking:
    # the delivery stays running and the queued request stays queued.
    assert len(started) == 1
    delivery_job = started[0]
    assert delivery_job.request.message_type == 'reply_delivery'
    assert delivery_job.status.value == 'running'
    assert delivery_job.job_id in execution_service.started
    assert dispatcher.get(queued_job_id).status.value == 'accepted'
    held_again = dispatcher.tick()
    assert held_again == ()
    assert dispatcher.get(delivery_job.job_id).status.value == 'running'

    # Neither the former timeout setting nor a day of elapsed time is turn
    # completion. The provider has not emitted a terminal decision.
    for timestamp in ('2026-03-30T00:01:01Z', '2026-03-31T00:00:00Z'):
        clock['now'] = timestamp
        assert dispatcher.tick() == ()
        assert dispatcher.get(delivery_job.job_id).status.value == 'running'
        assert dispatcher.get(queued_job_id).status.value == 'accepted'
        assert queued_job_id not in execution_service.started
        assert delivery_job.job_id not in execution_service.finished

    # The ordinary provider completion path releases the slot, even without
    # a reply-delivery runtime flag.
    update = ExecutionUpdate(
        job_id=delivery_job.job_id,
        items=(),
        decision=_decision(reply='processed result'),
        submission=execution_service._active[delivery_job.job_id],
    )
    monkeypatch.setattr(execution_service, 'poll', lambda: (update,))
    assert [job.job_id for job in dispatcher.poll_completions()] == [delivery_job.job_id]
    terminal = dispatcher.get(delivery_job.job_id)
    assert terminal is not None
    assert terminal.status.value == 'completed'
    assert terminal.terminal_decision['reason'] == 'task_complete'
    assert dispatcher.inbox('claude')['item_count'] == 1
    assert dispatcher.inbox('claude')['head']['event_type'] == 'task_request'
    assert [(job.job_id, job.status.value) for job in dispatcher.tick()] == [(queued_job_id, 'running')]


def test_dispatcher_tick_keeps_live_running_reply_delivery_head_with_execution_service(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-reply-delivery-live-running'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    execution_service = DeferredReplyDeliveryExecutionService()
    dispatcher = JobDispatcher(
        layout,
        config,
        registry,
        execution_service=execution_service,
        clock=lambda: '2026-03-30T00:00:00Z',
    )

    reply_receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='question for codex',
            task_id='task-reply-live-running',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    reply_job_id = reply_receipt.jobs[0].job_id
    dispatcher.tick()
    dispatcher.complete(reply_job_id, _decision(reply='reply for claude'))

    started = dispatcher.tick()

    assert len(started) == 1
    delivery_job = started[0]
    assert delivery_job.request.message_type == 'reply_delivery'
    assert delivery_job.status.value == 'running'
    assert delivery_job.job_id in execution_service.started
    assert delivery_job.job_id in execution_service._active

    repaired = dispatcher.tick()

    assert repaired == ()
    still_running = dispatcher.get(delivery_job.job_id)
    assert still_running is not None
    assert still_running.status.value == 'running'
    assert dispatcher.inbox('claude')['item_count'] == 1


def test_dispatcher_tick_repairs_stale_running_reply_delivery_head_with_execution_service(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-reply-delivery-repair'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    execution_service = ActiveReplyDeliveryExecutionService()
    dispatcher = JobDispatcher(
        layout,
        config,
        registry,
        execution_service=execution_service,
        clock=lambda: '2026-03-30T00:00:00Z',
    )

    reply_receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='question for codex',
            task_id='task-reply-repair',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    reply_job_id = reply_receipt.jobs[0].job_id
    dispatcher.tick()
    dispatcher.complete(reply_job_id, _decision(reply='reply for claude'))

    created = prepare_reply_deliveries(dispatcher)
    assert len(created) == 1
    delivery_job = created[0]
    inbox = dispatcher.inbox('claude')
    assert inbox['head'] is not None
    head_record = InboundEventStore(layout).get_latest('claude', inbox['head']['inbound_event_id'])
    assert head_record is not None
    assert delivery_job_id_from_payload(head_record.payload_ref) == delivery_job.job_id

    dispatcher._state.remove_queued('claude', delivery_job.job_id)
    dispatcher._state.mark_active('claude', delivery_job.job_id)
    dispatcher._append_job(replace(delivery_job, status=JobStatus.RUNNING, updated_at='2026-03-30T00:00:20Z'))

    repaired = dispatcher.tick()

    stale = dispatcher.get(delivery_job.job_id)
    assert stale is not None
    assert stale.status.value == 'incomplete'
    assert stale.terminal_decision['reason'] == 'reply_delivery_stale_running_repaired'
    # The stale running job is terminalized; the reply requeues (restart
    # repair cannot know whether the prompt was accepted), a fresh delivery
    # job starts and holds under the no-flag execution service.
    assert any(job.request.message_type == 'reply_delivery' and job.status.value == 'running' for job in repaired)
    assert dispatcher.inbox('claude')['item_count'] == 1
    assert dispatcher.inbox('claude')['head']['event_type'] == 'task_reply'


def test_dispatcher_shutdown_terminalizes_reply_delivery_without_spawning_replacement(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-reply-delivery-shutdown'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _provider_config('codex', 'claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', project_id=ctx.project_id, layout=layout, pid=101))
    registry.upsert(_runtime('claude', project_id=ctx.project_id, layout=layout, pid=102))
    execution_service = DeferredReplyDeliveryExecutionService()
    dispatcher = JobDispatcher(
        layout,
        config,
        registry,
        execution_service=execution_service,
        auto_reply_delivery_on_complete=True,
        clock=lambda: '2026-03-30T00:00:00Z',
    )

    reply_receipt = dispatcher.submit(
        MessageEnvelope(
            project_id=ctx.project_id,
            to_agent='codex',
            from_actor='claude',
            body='question for codex',
            task_id='task-reply-shutdown',
            reply_to=None,
            message_type='ask',
            delivery_scope=DeliveryScope.SINGLE,
        )
    )
    reply_job_id = reply_receipt.jobs[0].job_id
    dispatcher.tick()
    dispatcher.complete(reply_job_id, _decision(reply='reply for claude'))

    started = dispatcher.tick()
    assert len(started) == 1
    delivery_job = started[0]
    assert delivery_job.request.message_type == 'reply_delivery'
    assert delivery_job.status.value == 'running'

    dispatcher.disable_auto_reply_delivery()
    terminated = dispatcher.terminate_nonterminal_jobs(shutdown_reason='stop_all', forced=False)

    assert len(terminated) == 1
    terminal = dispatcher.get(delivery_job.job_id)
    assert terminal is not None
    assert terminal.status is JobStatus.INCOMPLETE
    assert terminal.terminal_decision is not None
    assert terminal.terminal_decision['reason'] == 'project_shutdown'
    latest_by_job = {
        record.job_id: record
        for record in dispatcher._job_store.list_agent('claude')
    }
    reply_delivery_jobs = [
        record
        for record in latest_by_job.values()
        if record.request.message_type == 'reply_delivery'
    ]
    pending_delivery_jobs = [
        record
        for record in reply_delivery_jobs
        if record.status in {JobStatus.ACCEPTED, JobStatus.QUEUED, JobStatus.RUNNING}
    ]
    assert [record.job_id for record in reply_delivery_jobs] == [delivery_job.job_id]
    assert pending_delivery_jobs == []
    inbox = dispatcher.inbox('claude')
    assert inbox['head'] is not None
    head = InboundEventStore(layout).get_latest('claude', inbox['head']['inbound_event_id'])
    assert head is not None
    assert head.status is InboundEventStatus.QUEUED
    assert delivery_job_id_from_payload(head.payload_ref) is None
