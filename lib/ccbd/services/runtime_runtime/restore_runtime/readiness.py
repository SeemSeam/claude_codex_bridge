from __future__ import annotations

from agents.models import AgentState, AgentValidationError

from .helpers import restore_attachment_kwargs, runtime_is_active, touch_active_runtime

_PANE_BACKED_MODE = 'pane-backed'
_FAILED_OR_STOPPING_STATES = frozenset({AgentState.FAILED, AgentState.STOPPING})
_INTENTIONAL_STOP_DESIRED_STATE = 'stopped'


def ensure_runtime_ready(
    *,
    layout,
    registry,
    restore_store,
    attach_runtime_fn,
    restore_runtime_fn,
    clock,
    agent_name: str,
):
    spec = registry.spec_for(agent_name)
    runtime = registry.get(spec.name)
    if runtime_is_active(runtime):
        return touch_active_runtime(registry=registry, runtime=runtime, timestamp=clock())

    restore_state = restore_store.load(spec.name)
    if runtime is None and restore_state is None:
        raise AgentValidationError(f'agent {spec.name} has no runtime or restore state; start it first')
    blocked = readiness_block_reason(spec=spec, runtime=runtime)
    if blocked is not None:
        raise AgentValidationError(f'agent {spec.name} {blocked}; start it first')
    attached = attach_runtime_fn(
        **restore_attachment_kwargs(layout=layout, spec=spec, runtime=runtime),
        health='restored' if restore_state is not None else 'healthy',
    )
    if restore_state is not None:
        restore_runtime_fn(spec.name)
        refreshed = registry.get(spec.name)
        if refreshed is not None:
            return refreshed
    return attached


def readiness_block_reason(*, spec, runtime) -> str | None:
    """Why an inactive runtime must stay as it is instead of becoming idle.

    Readiness is bookkeeping, never recovery: it proves nothing about a live
    provider, so it must not turn a failed, intentionally stopped, or binding-less
    pane-backed runtime into a healthy-looking one. Only headless and pty-backed
    runtimes need no binding; everything else is mounted or recovered by
    supervision before queued work may claim it.
    """
    if runtime is None:
        return 'has no runtime binding' if _requires_binding(spec) else None
    state = getattr(runtime, 'state', None)
    if state in _FAILED_OR_STOPPING_STATES:
        return f'runtime is {getattr(state, "value", state)}'
    if (
        state is AgentState.STOPPED
        and _text(getattr(runtime, 'desired_state', None)) == _INTENTIONAL_STOP_DESIRED_STATE
    ):
        return 'runtime was stopped by request'
    if _requires_binding(spec) and not _text(getattr(runtime, 'runtime_ref', None)):
        return 'runtime has no actionable binding'
    return None


def _requires_binding(spec) -> bool:
    mode = getattr(spec, 'runtime_mode', None)
    return str(getattr(mode, 'value', mode) or '').strip().lower() == _PANE_BACKED_MODE


def _text(value) -> str:
    return str(value or '').strip()


__all__ = ['ensure_runtime_ready', 'readiness_block_reason']
