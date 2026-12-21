"""Private move transaction owned by the reload apply orchestration.

Integrates the namespace owner's ``MovePaneJournal`` and the runtime owner's
``MoveAuthorityJournal`` around the single reload apply transaction: both
journals are armed before the first mutation, every precommit failure or
exception rolls them back (authoritative persisted state first, physical
namespace second), and only a confirmed graph publication commits them.
Nothing here recreates namespaces, respawns workers, or restores a predecessor
after the graph reference swap — the swap is the commit point.
"""
from __future__ import annotations

from types import SimpleNamespace

from ccbd.reload_apply_results import (
    message_of,
    not_published_diagnostics,
    reason_of,
    runtime_residue,
    stage_result,
)
from ccbd.reload_move_recovery import (
    begin_move_recovery_intent,
    clear_move_recovery,
    consume_move_fault,
    fence_move_recovery,
    move_recovery_holder,
    update_move_recovery_stage,
)
from ccbd.reload_transaction_records import graph_signature


class MoveFaultInjectionError(Exception):
    """A fault rule fired at a named move transaction stage."""

    def __init__(self, stage: str, payload: dict[str, object]) -> None:
        super().__init__(str(payload.get('error') or f'reload move fault injected at {stage}'))
        self.stage = str(stage)
        self.payload = dict(payload)


_MOVE_JOURNAL_STAGES = (
    'before_namespace_patch',
    'after_namespace_patch',
    'after_runtime_mount',
    'before_signatures',
    'before_graph_swap',
)


class MoveTransaction:
    """In-memory move transaction; never serialized into reload results."""

    def __init__(
        self,
        app,
        *,
        old_graph,
        target_graph,
        plan,
        namespace,
        pane_journal=None,
        authority_journal=None,
        marker=None,
    ) -> None:
        self._app = app
        self._old_graph = old_graph
        self._target_graph = target_graph
        self._plan = plan
        self._namespace = namespace
        self._pane_journal = pane_journal
        self._authority_journal = authority_journal
        self._marker = marker
        self._settled = False
        self._signatures_written = False
        self._summary: dict[str, object] | None = None

    @property
    def active(self) -> bool:
        return self._pane_journal is not None or self._authority_journal is not None

    @property
    def pane_journal(self):
        return self._pane_journal

    @property
    def authority_journal(self):
        return self._authority_journal

    @property
    def committed(self) -> bool:
        return bool(self._summary and self._summary.get('commit') == 'published')

    @property
    def marker(self):
        return self._marker

    def note_signatures(self) -> None:
        """Record that publish-path signature writes happened (exception safety)."""
        self._signatures_written = True

    def evidence(self) -> dict[str, object]:
        return {
            'pane_journal': _journal_summary(self._pane_journal, 'to_record'),
            'authority_journal': _journal_summary(self._authority_journal, 'to_record'),
            'old_config_signature': graph_signature(self._old_graph),
            'target_config_signature': graph_signature(self._target_graph),
        }

    # -- fault injection -------------------------------------------------------

    def fault(self, stage: str) -> dict[str, object] | None:
        """Consume a matching reload-move fault rule at this stage, once."""
        if not self.active or stage not in _MOVE_JOURNAL_STAGES:
            return None
        try:
            return consume_move_fault(self._app, stage)
        except Exception:
            return None

    # -- stage evidence --------------------------------------------------------

    def mark_stage(self, stage: str) -> None:
        if not self.active:
            return
        try:
            self._marker = update_move_recovery_stage(self._app, self._marker, stage=stage)
        except Exception:
            pass

    # -- abort -----------------------------------------------------------------

    def abort(self, *, stage: str, signatures: dict[str, object] | None = None) -> dict[str, object]:
        """Compensate a precommit failure: persisted authority first, then physical.

        Idempotent; never raises. An incomplete compensation upgrades the
        recovery marker to a durable fence so ensure cannot destroy the
        namespace afterwards.
        """
        if self._settled:
            assert self._summary is not None
            return dict(self._summary)
        runtime = _rollback_journal(self._authority_journal)
        physical = _rollback_journal(self._pane_journal)
        runtime_state = _journal_state(runtime)
        physical_state = _journal_state(physical)
        signatures_state = (
            _signatures_state(signatures)
            if signatures is not None
            else ('written' if self._signatures_written else 'untouched')
        )
        complete = bool(
            runtime.get('complete', True)
            and physical.get('complete', True)
            and signatures_state in {'untouched', 'restored'}
        )
        summary: dict[str, object] = {
            'attempted': True,
            'complete': complete,
            'physical': physical_state,
            'runtime': runtime_state,
            'checkpoint': _checkpoint_state(runtime),
            'signatures': signatures_state,
            'recovery_required': not complete,
            'actions': [*runtime.get('actions', ()), *physical.get('actions', ())],
            'conflicts': [*runtime.get('conflicts', ()), *physical.get('conflicts', ())],
            'errors': [*runtime.get('errors', ()), *physical.get('errors', ())],
        }
        self._settle(stage='aborted_recovered' if complete else stage, summary=summary)
        return dict(summary)

    # -- commit ----------------------------------------------------------------

    def commit(self) -> dict[str, object]:
        """Finalize after the confirmed graph swap; never rolls back.

        Deferred source retirement happens here and only here. Degraded
        cleanup is reported, never raised, and never fails the publication.
        """
        if self._settled:
            assert self._summary is not None
            return dict(self._summary)
        physical = _commit_journal(self._pane_journal)
        runtime = _commit_journal(self._authority_journal)
        complete = bool(physical.get('complete', True) and runtime.get('complete', True))
        summary: dict[str, object] = {
            'attempted': True,
            'complete': complete,
            'commit': 'published',
            'physical': _commit_state(physical),
            'runtime': 'committed',
            'checkpoint': 'committed',
            'signatures': 'committed',
            'cleanup_degraded': not complete,
            'recovery_required': False,
            'actions': [*runtime.get('actions', ()), *physical.get('actions', ())],
            'conflicts': [*runtime.get('conflicts', ()), *physical.get('conflicts', ())],
            'errors': [*runtime.get('errors', ()), *physical.get('errors', ())],
        }
        self._settle(stage='published', summary=summary)
        return dict(summary)

    # -- fencing ---------------------------------------------------------------

    def fence(self, *, stage: str, reason: str, summaries: dict[str, object] | None = None) -> dict[str, object]:
        """Preserve evidence and fence unresolved recovery; no speculative undo."""
        if self._settled:
            assert self._summary is not None
            return dict(self._summary)
        summary = {
            'attempted': True,
            'complete': False,
            'physical': 'unknown',
            'runtime': 'unknown',
            'checkpoint': 'unknown',
            'signatures': 'untouched',
            'recovery_required': True,
            'conflicts': [f'{stage}:{reason}'],
            'errors': [],
        }
        self._persist_fence(stage=stage, reason=reason, summary=summary, summaries=summaries)
        self._settled = True
        self._summary = summary
        return dict(summary)

    def _persist_fence(
        self,
        *,
        stage: str,
        reason: str,
        summary: dict[str, object],
        summaries: dict[str, object] | None = None,
    ) -> None:
        """Persist the durable fence; an unfenceable state is recorded, not swallowed."""
        try:
            fence_result = fence_move_recovery(
                self._app,
                self._marker,
                stage=stage,
                reason=reason,
                summaries={**summary, **dict(summaries or {}), **self.evidence()},
                old_config_signature=graph_signature(self._old_graph) or '',
                target_config_signature=graph_signature(self._target_graph) or '',
            )
        except Exception as exc:
            fence_result = {'fenced': False, 'fence_error': f'{type(exc).__name__}: {exc}'}
        if not fence_result.get('fenced'):
            summary['errors'] = [
                *summary.get('errors', ()),
                f"recovery_fence_unavailable:{stage}:{fence_result.get('fence_error') or 'unpersisted'}",
            ]

    def _settle(self, *, stage: str, summary: dict[str, object]) -> None:
        self._settled = True
        if summary.get('recovery_required'):
            self._persist_fence(stage=stage, reason='move_recovery_incomplete', summary=summary)
            self._summary = summary
            return
        self._summary = summary
        try:
            clear_move_recovery(self._app)
        except Exception:
            pass


def plan_moves_agents(plan) -> bool:
    return bool(_plan_move_agents(plan))


def _plan_move_agents(plan) -> tuple[str, ...]:
    agents: list[str] = []
    for item in tuple((plan or {}).get('operations') or ()):
        if not isinstance(item, dict):
            continue
        if str(item.get('op') or '') != 'move_agent':
            continue
        agent_name = str(item.get('agent') or '').strip()
        if agent_name and agent_name not in agents:
            agents.append(agent_name)
    return tuple(agents)


def _plan_move_evidence(plan):
    """The planned move set in the patch-result shape the journal reads.

    The runtime owner's factory only consumes ``moved_agents`` /
    ``moved_agent_windows`` mappings for admission; the physical evidence is
    re-derived and authenticated inside the patch path itself.
    """
    moved_agents: dict[str, str] = {}
    moved_agent_windows: dict[str, str] = {}
    for item in tuple((plan or {}).get('operations') or ()):
        if not isinstance(item, dict):
            continue
        if str(item.get('op') or '') != 'move_agent':
            continue
        agent_name = str(item.get('agent') or '').strip()
        target_window = str(item.get('to_window') or '').strip()
        if agent_name:
            moved_agents[agent_name] = target_window
            moved_agent_windows[agent_name] = target_window
    return SimpleNamespace(
        moved_agents=moved_agents,
        moved_agent_windows=moved_agent_windows,
    )


def arm_move_transaction(
    app,
    old_graph,
    target_graph,
    plan,
    namespace,
    *,
    move_pane_journal_fn=None,
    prepare_move_authority_journal_fn=None,
):
    """Arm both owner journals before any mutation for move plans.

    Returns ``(transaction, failure_result)``. ``failure_result`` is a blocked
    stage result when preparation or admission refuses pre-mutation; no journal
    is armed in that case and nothing has mutated.
    """
    if not plan_moves_agents(plan):
        return None, None
    old_topology = topology_for(app, old_graph)
    new_topology = topology_for(app, target_graph)
    try:
        pane_journal = _pane_journal_factory(move_pane_journal_fn)(
            _pane_controller(app),
            old_topology=old_topology,
            new_topology=new_topology,
            current=namespace,
        )
        authority_journal = _authority_factory(prepare_move_authority_journal_fn)(
            old_graph,
            target_graph,
            patch_result=_plan_move_evidence(plan),
        )
        admission = None
        blocked = getattr(authority_journal, 'blocked_result', None)
        if callable(blocked):
            admission = blocked()
    except Exception as exc:
        return None, _preparation_failed(old_graph, target_graph, plan, exc)
    if admission is not None:
        return None, _admission_refused(old_graph, target_graph, plan, admission)
    # Fail closed: a move without verified durable intent never starts. Both
    # refusals happen before any physical mutation.
    if move_recovery_holder(app) is None:
        return None, _intent_refused(
            old_graph,
            target_graph,
            plan,
            'move_recovery_intent_unavailable',
            'daemon holder identity unavailable; a move without a durable crash fence is refused',
        )
    try:
        marker = begin_move_recovery_intent(
            app,
            old_config_signature=graph_signature(old_graph) or '',
            target_config_signature=graph_signature(target_graph) or '',
            stage='armed',
            affected_agents=_plan_move_agents(plan),
            namespace_epoch=getattr(namespace, 'namespace_epoch', None),
        )
    except Exception as exc:
        return None, _intent_refused(
            old_graph,
            target_graph,
            plan,
            'move_recovery_intent_write_failed',
            str(exc),
        )
    transaction = MoveTransaction(
        app,
        old_graph=old_graph,
        target_graph=target_graph,
        plan=plan,
        namespace=namespace,
        pane_journal=pane_journal,
        authority_journal=authority_journal,
        marker=marker,
    )
    return transaction, None


def move_recovery_untouched() -> dict[str, object]:
    return {
        'attempted': False,
        'complete': True,
        'physical': 'untouched',
        'runtime': 'untouched',
        'checkpoint': 'untouched',
        'signatures': 'untouched',
        'recovery_required': False,
    }


def fault_namespace_patch_result(payload: dict[str, object]):
    from ccbd.services.project_namespace_runtime import NamespacePatchApplyResult

    return NamespacePatchApplyResult(
        status='failed',
        diagnostics={
            'reason': 'move_fault_injection',
            'fault_stage': str(payload.get('fault_stage') or ''),
            'error_type': 'fault_injection',
            'error': str(payload.get('error') or ''),
            **not_published_diagnostics(runtime_authority_written=False),
        },
    )


def fault_runtime_mount_result(payload: dict[str, object]):
    from ccbd.reload_runtime_mount_models import AdditiveRuntimeMountResult

    return AdditiveRuntimeMountResult(
        status='failed',
        diagnostics={
            'reason': 'move_fault_injection',
            'fault_stage': str(payload.get('fault_stage') or ''),
            'error_type': 'fault_injection',
            'error': str(payload.get('error') or ''),
            **not_published_diagnostics(),
        },
    )


def fault_publish_error(payload: dict[str, object]) -> MoveFaultInjectionError:
    return MoveFaultInjectionError(str(payload.get('fault_stage') or ''), payload)


def _preparation_failed(old_graph, target_graph, plan, exc: Exception):
    return stage_result(
        'blocked',
        'move_transaction',
        old_graph,
        target_graph,
        plan,
        diagnostics={
            'reason': 'move_transaction_preparation_failed',
            'message': str(exc),
            'error_type': type(exc).__name__,
            'error': str(exc),
            'move_recovery': move_recovery_untouched(),
            **not_published_diagnostics(),
        },
    )


def _admission_refused(old_graph, target_graph, plan, admission):
    return stage_result(
        'blocked',
        'move_admission',
        old_graph,
        target_graph,
        plan,
        runtime_mount=admission,
        diagnostics={
            'reason': reason_of(admission, fallback='move_admission_refused'),
            'message': message_of(admission),
            'runtime_residue': runtime_residue(admission),
            'move_recovery': move_recovery_untouched(),
            **not_published_diagnostics(),
        },
    )


def _intent_refused(old_graph, target_graph, plan, reason: str, message: str):
    return stage_result(
        'blocked',
        'move_transaction',
        old_graph,
        target_graph,
        plan,
        diagnostics={
            'reason': reason,
            'message': message,
            'move_recovery': move_recovery_untouched(),
            **not_published_diagnostics(),
        },
    )


def _rollback_journal(journal) -> dict[str, object]:
    if journal is None:
        return {'attempted': False, 'complete': True}
    try:
        summary = journal.rollback()
    except Exception as exc:
        return {'attempted': True, 'complete': False, 'errors': [f'rollback raised: {exc}']}
    return summary if isinstance(summary, dict) else {'attempted': True, 'complete': False}


def _commit_journal(journal) -> dict[str, object]:
    if journal is None:
        return {'attempted': False, 'complete': True}
    try:
        summary = journal.commit()
    except Exception as exc:
        return {'attempted': True, 'complete': False, 'errors': [f'commit raised: {exc}']}
    return summary if isinstance(summary, dict) else {'attempted': True, 'complete': False}


def _journal_summary(journal, method: str) -> dict[str, object] | None:
    if journal is None:
        return None
    to_record = getattr(journal, method, None)
    if not callable(to_record):
        return None
    try:
        summary = to_record()
    except Exception:
        return None
    return dict(summary) if isinstance(summary, dict) else None


def _journal_state(summary: dict[str, object]) -> str:
    if not summary.get('attempted'):
        return 'untouched'
    if summary.get('complete'):
        return 'restored'
    return 'conflict' if summary.get('conflicts') else 'partial'


def _commit_state(summary: dict[str, object]) -> str:
    if not summary.get('attempted'):
        return 'untouched'
    if summary.get('complete'):
        return 'committed'
    return 'degraded'


def _checkpoint_state(runtime_summary: dict[str, object]) -> str:
    agents = dict(runtime_summary.get('agents') or {})
    states = [
        str((detail or {}).get('checkpoint') or '')
        for detail in agents.values()
        if isinstance(detail, dict)
    ]
    states = [state for state in states if state]
    if not states:
        return 'untouched' if not runtime_summary.get('attempted') else 'restored'
    for state in ('conflict', 'partial', 'restored'):
        if state in states:
            return state
    return 'untouched'


def _signatures_state(signatures: dict[str, object] | None) -> str:
    if signatures is None:
        return 'untouched'
    if not signatures.get('attempted'):
        return 'untouched'
    return 'restored' if signatures.get('complete') else 'partial'


def _pane_controller(app):
    controller = getattr(app, 'project_namespace', None)
    if controller is None:
        raise RuntimeError('move transaction requires a project namespace controller')
    return controller


def _pane_journal_factory(override):
    if override is not None:
        return override
    from ccbd.services.project_namespace_runtime.move_patch_recovery import (
        move_pane_journal as factory,
    )

    return factory


def _authority_factory(override):
    if override is not None:
        return override
    from ccbd.reload_runtime_move import prepare_move_authority_journal as factory

    return factory


def topology_for(app, graph):
    from ccbd.reload_apply_namespace import topology_for as _topology_for

    return _topology_for(app, graph.config)


__all__ = [
    'MoveFaultInjectionError',
    'MoveTransaction',
    'arm_move_transaction',
    'fault_namespace_patch_result',
    'fault_publish_error',
    'fault_runtime_mount_result',
    'move_recovery_untouched',
    'plan_moves_agents',
]
