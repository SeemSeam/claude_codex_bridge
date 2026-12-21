from __future__ import annotations

from agents.models import AgentState
from ccbd.app_runtime.request_guard import lifecycle_is_stopping
from ccbd.services.lifecycle import CcbdLifecycleStore
from ccbd.system import utc_now
from message_bureau.callback_edges import CallbackEdgeState

from .demand import BureauStores, resolve_stores, scan_demand
from .models import DEMAND_REASONS, ResidencyObservation, ResidencyReason
from ..lifecycle_start_runtime.recovery_runtime.slots import agent_is_draining

_SETTLED_EDGE_STATES = frozenset({CallbackEdgeState.DONE, CallbackEdgeState.FAILED, CallbackEdgeState.TIMED_OUT})


def lifecycle_stop_state(dispatcher) -> str:
    try:
        lifecycle = CcbdLifecycleStore(dispatcher._layout).load()
    except Exception:
        return 'unknown'
    return 'stopping' if lifecycle_is_stopping(lifecycle) else 'running'


def _known_agent(dispatcher, agent_name: str) -> bool:
    try:
        dispatcher._registry.spec_for(agent_name)
    except Exception:
        return False
    return True


def gate_reason(dispatcher, agent_name: str) -> ResidencyReason | None:
    """Cheap stop gates checked before any ledger is read."""
    stop = lifecycle_stop_state(dispatcher)
    if stop == 'stopping':
        return ResidencyReason.LIFECYCLE_STOPPING
    if stop == 'unknown':
        return ResidencyReason.LIFECYCLE_UNKNOWN
    if not _known_agent(dispatcher, agent_name):
        return ResidencyReason.UNKNOWN_AGENT
    return None


def policy_reason(dispatcher, agent_name: str) -> ResidencyReason | None:
    spec = dispatcher._registry.spec_for(agent_name)
    if bool(getattr(spec, 'dispatch_disabled', False)):
        return ResidencyReason.AGENT_DISABLED
    runtime = dispatcher._registry.get(agent_name)
    if runtime is not None and (runtime.desired_state == 'stopped' or runtime.state is AgentState.STOPPING):
        return ResidencyReason.AGENT_STOPPED
    if agent_is_draining(dispatcher, agent_name):
        return ResidencyReason.DRAINING
    return None


def evaluate(dispatcher, agent_name: str, *, mode: str, generation: int, attempts: int = 0, clock=utc_now) -> ResidencyObservation:
    """Observe one agent: stop gates, then the real pending head, then dispatch policy."""
    observed_at = clock()
    gate = gate_reason(dispatcher, agent_name)
    if gate is not None:
        return ResidencyObservation(
            agent_name=agent_name,
            reason=gate,
            demand=None,
            actionable=False,
            head=None,
            busy=False,
            observed_at=observed_at,
            generation=generation,
            attempts=attempts,
            mode=mode,
        )
    scan = scan_demand(dispatcher, agent_name, resolve_stores(dispatcher))
    head = scan.head
    if head is None:
        return ResidencyObservation(
            agent_name=agent_name,
            reason=ResidencyReason.ACTIVE_JOB if scan.active_job_id is not None else ResidencyReason.IDLE,
            demand=False,
            actionable=False,
            head=None,
            busy=scan.active_job_id is not None,
            observed_at=observed_at,
            generation=generation,
            attempts=attempts,
            mode=mode,
            pending_count=scan.pending_count,
            stale_heads=scan.stale_heads,
            summary_drift=scan.summary_drift,
        )
    policy = policy_reason(dispatcher, agent_name)
    reason = policy or head.reason
    return ResidencyObservation(
        agent_name=agent_name,
        reason=reason,
        demand=True,
        actionable=scan.active_job_id is None and policy is None and reason in DEMAND_REASONS,
        head=head,
        busy=scan.active_job_id is not None,
        observed_at=observed_at,
        generation=generation,
        attempts=attempts,
        mode=mode,
        pending_count=scan.pending_count,
        stale_heads=scan.stale_heads,
        summary_drift=scan.summary_drift,
    )


def hint_fingerprint(dispatcher, agent_name: str, stores: BureauStores | None = None) -> tuple:
    """Cheap change signal for one agent: mailbox summary, dispatcher slot and open chain edges.

    Reconciliation compares it between passes; a difference means a hint may have
    been lost and the agent is scheduled for a full evaluation.
    """
    stores = stores or resolve_stores(dispatcher)
    summary = None
    if stores.mailbox is not None:
        try:
            record = stores.mailbox.load(agent_name)
        except Exception:
            summary = 'unreadable'
        else:
            if record is not None:
                summary = (
                    record.summary_version,
                    record.queue_depth,
                    record.pending_reply_count,
                    record.active_inbound_event_id,
                    record.head_inbound_event_id,
                    record.head_status,
                    record.head_payload_ref,
                    record.lease_version,
                )
    edges = None
    if stores.callback_edges is not None:
        edges = tuple(
            sorted(
                (edge.edge_id, edge.state.value, edge.continuation_job_id)
                for edge in stores.callback_edges.list_latest()
                if edge.callback_target_agent == agent_name and edge.state not in _SETTLED_EDGE_STATES
            )
        )
    state = dispatcher._state
    return (summary, state.active_job(agent_name), state.queue_depth(agent_name), edges)


__all__ = ['evaluate', 'gate_reason', 'hint_fingerprint', 'lifecycle_stop_state', 'policy_reason']
