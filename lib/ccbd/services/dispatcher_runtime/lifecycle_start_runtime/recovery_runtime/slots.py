from __future__ import annotations

from dataclasses import is_dataclass, replace
from types import SimpleNamespace

from agents.models import AgentState, AgentValidationError
from ccbd.api_models import TargetKind
from ccbd.app_runtime.request_guard import lifecycle_is_stopping
from ccbd.reload_drain import DrainQueueStore
from ccbd.services.lifecycle import CcbdLifecycleStore
from ccbd.services.runtime_recovery_policy import (
    HARD_BLOCKED_RUNTIME_HEALTHS,
    herdr_auto_restore_mode,
    herdr_recovery_capable,
    normalized_runtime_health,
    runtime_health_recoverable,
    should_record_recovery_capability_block,
)
from ccbd.supervision.recovery_context import build_recovery_context
from ccbd.supervision.recovery_transitions import mark_recovery_blocked
from ccbd.supervision.store import SupervisionEventStore
from provider_core.registry import TEST_DOUBLE_PROVIDER_NAMES

from ..models import QueuedTargetSlot
from .support import can_attempt_runtime_recovery

RUNNABLE_AGENT_STATES = frozenset({AgentState.IDLE, AgentState.STARTING, AgentState.DEGRADED})
# Headless and pty runtimes carry no pane ref; every other runtime needs one to be actionable.
BINDING_FREE_BACKEND_TYPES = frozenset({"headless", "pty-backed"})


def _degraded_runtime_action(dispatcher, runtime) -> str:
    health = normalized_runtime_health(runtime)
    if health in HARD_BLOCKED_RUNTIME_HEALTHS:
        return "blocked"
    if not herdr_recovery_capable(runtime):
        return "blocked"
    if not runtime_health_recoverable(runtime):
        return "keep"
    if not can_attempt_runtime_recovery(dispatcher, runtime):
        return "drop"
    return "refresh"


def _refresh_runtime(dispatcher, agent_name: str):
    try:
        return dispatcher._runtime_service.refresh_provider_binding(agent_name, recover=True)
    except Exception:
        return None


def _refreshed_slot(slot: QueuedTargetSlot, refreshed):
    if refreshed is None or refreshed.state not in RUNNABLE_AGENT_STATES:
        return None
    refreshed_health = normalized_runtime_health(refreshed)
    if refreshed_health in HARD_BLOCKED_RUNTIME_HEALTHS or runtime_health_recoverable(refreshed):
        return None
    return _runnable_slot(slot, refreshed)


def _record_lifecycle_recovery_blocked(dispatcher, runtime) -> None:
    if not should_record_recovery_capability_block(runtime):
        return
    event_store = _supervision_event_store(dispatcher)
    if event_store is None:
        return
    occurred_at = _dispatcher_clock(dispatcher)()
    prior_health = normalized_runtime_health(runtime) or str(getattr(runtime, "health", "") or "")
    mode = herdr_auto_restore_mode(runtime)
    ctx = build_recovery_context(
        project_id=_dispatcher_project_id(dispatcher, runtime),
        agent_name=runtime.agent_name,
        runtime=runtime,
        registry=dispatcher._registry,
        runtime_service=dispatcher._runtime_service,
        remount_project_fn=None,
        clock=_dispatcher_clock(dispatcher),
        event_store=event_store,
        align_runtime_authority_fn=lambda value: value,
        upsert_if_changed_fn=lambda value, **updates: _upsert_runtime(dispatcher, value, **updates),
        is_in_backoff_window_fn=lambda *_args, **_kwargs: False,
        should_reflow_project_namespace_fn=lambda *_args, **_kwargs: False,
    )
    mark_recovery_blocked(
        ctx,
        runtime=runtime,
        occurred_at=occurred_at,
        prior_health=prior_health,
        reason=f"herdr-auto-restore-{mode}-not-recovery-capable",
    )


def _supervision_event_store(dispatcher):
    store = getattr(dispatcher, "_supervision_event_store", None)
    if store is not None:
        return store
    store = getattr(dispatcher, "_event_store", None)
    if store is not None and not store.__class__.__name__.startswith("Job"):
        return store
    layout = getattr(dispatcher, "_layout", None)
    if layout is None:
        return None
    return SupervisionEventStore(layout)


def _dispatcher_clock(dispatcher):
    clock = getattr(dispatcher, "_clock", None)
    return clock if callable(clock) else (lambda: "")


def _dispatcher_project_id(dispatcher, runtime) -> str:
    value = str(getattr(dispatcher, "_project_id", "") or "").strip()
    if value:
        return value
    value = str(getattr(runtime, "project_id", "") or "").strip()
    if value:
        return value
    layout = getattr(dispatcher, "_layout", None)
    return str(getattr(layout, "project_id", "") or "").strip()


def _upsert_runtime(dispatcher, runtime, **updates):
    if is_dataclass(runtime):
        updated = replace(runtime, **updates)
    else:
        values = dict(vars(runtime))
        values.update(updates)
        updated = SimpleNamespace(**values)
    upsert = getattr(dispatcher._registry, "upsert_authority", None)
    if callable(upsert):
        return upsert(updated)
    upsert = getattr(dispatcher._registry, "upsert", None)
    if callable(upsert):
        return upsert(updated)
    return updated


def _text(value) -> str:
    return str(value or "").strip()


def runtime_binding_actionable(runtime) -> bool:
    """Whether a runtime carries a binding a provider execution can act on."""
    if runtime is None:
        return False
    if _text(getattr(runtime, 'desired_state', None)) == 'stopped':
        return False
    if _text(getattr(runtime, 'provider', None)).lower() in TEST_DOUBLE_PROVIDER_NAMES:
        return True
    if _text(getattr(runtime, "backend_type", None)).lower() in BINDING_FREE_BACKEND_TYPES:
        return True
    return bool(_text(getattr(runtime, "runtime_ref", None)))


def agent_accepts_dispatch(dispatcher, agent_name: str) -> bool:
    """A dispatch-disabled (parked) agent never takes queued work."""
    spec_for = getattr(getattr(dispatcher, "_registry", None), "spec_for", None)
    if not callable(spec_for):
        return True
    try:
        spec = spec_for(agent_name)
    except Exception:
        return False
    return not bool(getattr(spec, "dispatch_disabled", False))


def agent_is_draining(dispatcher, agent_name: str) -> bool:
    """An unload/replace drain owns the agent: dispatch neither starts nor recovers it."""
    layout = getattr(dispatcher, "_layout", None)
    if layout is None:
        return False
    try:
        return DrainQueueStore(layout).load().blocks_new_work_for(agent_name)
    except Exception:
        return True


def dispatch_suspended(dispatcher) -> bool:
    """Lifecycle intent: a stopping daemon takes no new queue head."""
    hook = getattr(dispatcher, "_dispatch_suspended_fn", None)
    if callable(hook):
        try:
            return bool(hook())
        except Exception:
            return True
    layout = getattr(dispatcher, "_layout", None)
    if layout is None:
        return False
    try:
        return lifecycle_is_stopping(CcbdLifecycleStore(layout).load())
    except Exception:
        return True


def _runnable_slot(slot: QueuedTargetSlot, runtime) -> QueuedTargetSlot | None:
    # Pre-claim gate: a missing or binding-less runtime never reaches claim,
    # queue removal, the running record, or provider injection.
    if runtime is None or runtime.state not in RUNNABLE_AGENT_STATES:
        return None
    if not runtime_binding_actionable(runtime):
        return None
    return replace(slot, runtime=runtime) if slot.runtime is not runtime else slot


def refresh_slot_runtime_for_start(dispatcher, slot: QueuedTargetSlot) -> QueuedTargetSlot | None:
    runtime = slot.runtime
    if slot.target_kind is not TargetKind.AGENT:
        return slot
    # A parked or draining agent neither starts queued work nor has its runtime
    # recovered by dispatch; supervision and the reload transaction own those.
    if not agent_accepts_dispatch(dispatcher, slot.target_name) or agent_is_draining(
        dispatcher, slot.target_name
    ):
        return None
    if runtime is None or runtime.state in {AgentState.STOPPED, AgentState.FAILED}:
        if dispatcher._runtime_service is None:
            return None
        try:
            ensured = dispatcher._runtime_service.ensure_ready(slot.target_name)
        except AgentValidationError:
            return None
        return _runnable_slot(slot, ensured)
    if runtime.state is not AgentState.DEGRADED:
        return _runnable_slot(slot, runtime)

    action = _degraded_runtime_action(dispatcher, runtime)
    if action == "blocked":
        _record_lifecycle_recovery_blocked(dispatcher, runtime)
        return None
    if action == "drop":
        return None
    if action == "keep":
        return _runnable_slot(slot, runtime)
    return _refreshed_slot(slot, _refresh_runtime(dispatcher, runtime.agent_name))


def _iter_queued_runtimes(dispatcher):
    if dispatch_suspended(dispatcher):
        return
    for agent_name in dispatcher._config.agents:
        if not agent_accepts_dispatch(dispatcher, agent_name):
            continue
        if dispatcher._state.active_job(agent_name) is not None:
            continue
        if dispatcher._state.queue_depth(agent_name) == 0:
            continue
        runtime = dispatcher._registry.get(agent_name)
        if runtime is None or runtime.state in {AgentState.STOPPED, AgentState.FAILED}:
            yield agent_name, runtime
            continue
        if runtime.state not in RUNNABLE_AGENT_STATES:
            continue
        yield agent_name, runtime


def iter_runnable_agent_slots(dispatcher):
    for agent_name, runtime in _iter_queued_runtimes(dispatcher):
        if runtime is None:
            yield QueuedTargetSlot(
                target_kind=TargetKind.AGENT,
                target_name=agent_name,
                runtime=None,
            )
            continue
        if runtime.state is AgentState.DEGRADED:
            action = _degraded_runtime_action(dispatcher, runtime)
            if action == "blocked":
                _record_lifecycle_recovery_blocked(dispatcher, runtime)
                continue
            if action == "drop":
                continue
        yield QueuedTargetSlot(
            target_kind=TargetKind.AGENT,
            target_name=agent_name,
            runtime=runtime,
        )


__all__ = [
    "RUNNABLE_AGENT_STATES",
    "agent_accepts_dispatch",
    "agent_is_draining",
    "dispatch_suspended",
    "iter_runnable_agent_slots",
    "refresh_slot_runtime_for_start",
    "runtime_binding_actionable",
]
