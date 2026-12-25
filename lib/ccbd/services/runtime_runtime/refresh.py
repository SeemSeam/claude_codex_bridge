from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from threading import RLock
from time import monotonic, sleep

from agents.models import AgentState, RuntimeBindingSource, normalize_runtime_binding_source
from ccbd.services.runtime_recovery_policy import (
    OMP_SUCCESSOR_PROOF_PENDING,
    PROVIDER_AUTH_REVOKED_RUNTIME_HEALTH,
    PROVIDER_RECOVERY_BLOCKED_RUNTIME_HEALTH,
    RUNTIME_RECOVERY_PROBING_HEALTH,
)

from ..provider_runtime_facts import build_provider_runtime_facts, ensure_provider_pane, load_provider_session
from ..project_namespace_runtime.slot_replacement import (
    inject_project_slot_recovery_hints,
    relabel_project_slot_pane,
    resolve_project_slot_recovery_context,
)

OMP_WORKER_VERIFY_POLL_S = 0.1


@dataclass(frozen=True)
class OmpRecoveryProof:
    """How the retained recovery of an OMP Worker pane stands after one verification of its successor.

    ``verified``: the successor answered as the exact childless worker of the same launch and now holds
    what its predecessor held. ``pending``: its control endpoint is still starting (``detail`` says why the
    last attempt could not reach it); the caller decides how long that may go on. ``refused``: everything
    else, a successor that must never take the predecessor's place.
    """

    state: str
    detail: str
    elapsed_s: float


@dataclass(frozen=True)
class _RetainedRecovery:
    intent: object
    started_at: float
    project_id: str
    pane_id: str | None
    tmux_socket_path: str | None
    daemon_generation: int | None

    def covers(self, runtime) -> bool:
        """The same pane of the same project socket under the same daemon: nothing placed elsewhere, or
        adopted by another daemon, is this recovery's successor."""
        return (
            runtime.project_id == self.project_id
            and runtime.pane_id == self.pane_id
            and runtime.tmux_socket_path == self.tmux_socket_path
            and runtime.daemon_generation == self.daemon_generation
        )


def _refusal(exc: Exception) -> str:
    text = str(exc).strip()
    return text or type(exc).__name__


class OmpWorkerRecovery:
    """The retained recovery of each dedicated OMP Worker pane, from before its respawn until supervision
    has verified the successor or refused it.

    Only the same-pane crash recovery of an OMP Worker pane takes part; every other runtime keeps the
    generic stability window. The intent is captured while the predecessor is provably gone and nothing
    was respawned yet, and the successor is never shown healthy on the strength of the respawn: the pane
    is marked provisional first, which neither dispatch nor ordinary residency nor a monitor tick accepts,
    and stays so until ``verify`` proves what runs in it. A retained intent is reused by every later
    refresh of the same pane while its successor awaits that proof.
    """

    def __init__(self, *, registry, monotonic_fn=monotonic, sleep_fn=sleep) -> None:
        self._registry = registry
        self._monotonic = monotonic_fn
        self._sleep = sleep_fn
        self._dispatcher = None
        self._retained: dict[str, _RetainedRecovery] = {}
        self._lock = RLock()

    def bind_dispatcher(self, dispatcher) -> None:
        """The dispatcher whose residency owns OMP Worker authentication."""
        self._dispatcher = dispatcher

    @staticmethod
    def applies(spec) -> bool:
        """The Agent's OMP pane is a dedicated Worker launch, the only pane whose successor must be verified."""
        if str(getattr(spec, 'provider', '') or '') != 'omp':
            return False
        from provider_backends.omp import worker

        return worker.enabled(spec)

    def prepare(self, runtime, session):
        """Before the respawn: the intent the successor will be verified against, retained; ``None`` without one.

        Residency proves the predecessor is gone and binds the session to the childless replacement command
        in the same call. While a successor of this pane still awaits its proof the window keeps its first
        start. A pane about to get another starts one of its own, under the intent already held when
        residency prepares nothing new (that pane's cold command is armed again).
        """
        if self._dispatcher is None:
            return None
        from ..dispatcher_runtime.residency_runtime import omp_recovery

        intent = omp_recovery.prepare(self._dispatcher, runtime, session)
        name = runtime.agent_name
        with self._lock:
            retained = self._retained.get(name)
            if retained is not None and not retained.covers(runtime):
                del self._retained[name]
                retained = None
            if retained is not None and not is_provisional(runtime):
                retained = replace(retained, started_at=self._monotonic())
            if intent is None:
                if retained is None:
                    return None
                omp_recovery.arm(session, retained.intent)
                self._retained[name] = retained
                return retained.intent
            self._retained[name] = (
                replace(retained, intent=intent)
                if retained is not None
                else _RetainedRecovery(
                    intent,
                    self._monotonic(),
                    runtime.project_id,
                    runtime.pane_id,
                    runtime.tmux_socket_path,
                    runtime.daemon_generation,
                )
            )
            return intent

    def provisional(self, runtime, patch_runtime_state_fn):
        """Mark the pane an unverified successor until its proof: probing, which ordinary residency, dispatch
        and a monitor tick all leave degraded. The marked row is returned."""
        if not callable(patch_runtime_state_fn):
            return runtime
        return patch_runtime_state_fn(
            runtime,
            state=AgentState.DEGRADED,
            reconcile_state='probing',
            lifecycle_state='recovering',
            last_failure_reason=OMP_SUCCESSOR_PROOF_PENDING,
        )

    def abandon(self, before, patch_runtime_state_fn):
        """Nothing was respawned after all: the pane is no longer marked a successor awaiting its proof."""
        if not callable(patch_runtime_state_fn):
            return before
        return patch_runtime_state_fn(
            before,
            reconcile_state=before.reconcile_state,
            lifecycle_state=before.lifecycle_state,
            last_failure_reason=before.last_failure_reason,
        )

    def prove(self, runtime, *, wait_s: float = 0.0) -> OmpRecoveryProof | None:
        """Verify the provisional successor against the retained intent; ``None`` when none is retained.

        A control endpoint still starting is asked again for up to ``wait_s``; anything else refuses at once.
        The intent is kept: the caller settles the runtime and releases it.
        """
        if self._dispatcher is None:
            return None
        name = runtime.agent_name
        with self._lock:
            retained = self._retained.get(name)
        refreshed = self._registry.get(name) or runtime
        if retained is None or not retained.covers(refreshed) or not is_provisional(refreshed):
            return None
        from ..dispatcher_runtime.residency_runtime import omp_recovery

        deadline = self._monotonic() + wait_s
        while True:
            try:
                omp_recovery.verify(self._dispatcher, refreshed, retained.intent)
            except ConnectionError as exc:
                now = self._monotonic()
                if now >= deadline:
                    return OmpRecoveryProof('pending', str(exc), now - retained.started_at)
                self._sleep(OMP_WORKER_VERIFY_POLL_S)
            except Exception as exc:
                return OmpRecoveryProof('refused', _refusal(exc), self._monotonic() - retained.started_at)
            else:
                return OmpRecoveryProof('verified', '', self._monotonic() - retained.started_at)

    def release(self, agent_name: str) -> None:
        with self._lock:
            self._retained.pop(agent_name, None)

    def request_residency_evaluation(self, agent_name: str) -> None:
        """Ask residency to judge this pane now: a verified successor is ready, not due at its next probe."""
        notify = getattr(getattr(self._dispatcher, '_residency', None), 'notify', None)
        if callable(notify):
            notify(agent_name)


def is_provisional(runtime) -> bool:
    """A runtime attached as an unverified OMP Worker successor: exactly what ``provisional`` publishes."""
    return (
        runtime is not None
        and getattr(runtime, 'state', None) is AgentState.DEGRADED
        and str(getattr(runtime, 'reconcile_state', '') or '').strip() == 'probing'
        and str(getattr(runtime, 'health', '') or '').strip().lower() == RUNTIME_RECOVERY_PROBING_HEALTH
        and getattr(runtime, 'last_failure_reason', None) == OMP_SUCCESSOR_PROOF_PENDING
    )


def _workspace_path(runtime) -> str:
    return str(getattr(runtime, 'workspace_path', '') or '').strip()


def _attach_missing_session(*, attach_runtime_fn, agent_name: str, workspace_path: str, runtime) -> object:
    return attach_runtime_fn(
        agent_name=agent_name,
        workspace_path=workspace_path,
        backend_type=runtime.backend_type,
        pid=runtime.pid,
        runtime_ref=runtime.runtime_ref,
        session_ref=runtime.session_ref,
        health='session-missing',
        slot_key=getattr(runtime, 'slot_key', None) or agent_name,
        window_id=getattr(runtime, 'window_id', None),
        workspace_epoch=getattr(runtime, 'workspace_epoch', None),
        binding_source=runtime.binding_source,
    )


@dataclass(frozen=True)
class _PaneResolution:
    pane_id: str | None
    blocked_health: str | None = None
    blocked_detail: str | None = None


def _session_recovery_block(session) -> tuple[str, str] | None:
    data = getattr(session, 'data', None)
    if not isinstance(data, dict):
        return None
    block = data.get('pane_recovery_block')
    if not isinstance(block, dict):
        return None
    reason = str(block.get('reason') or '').strip().lower()
    detail = str(block.get('detail') or '').strip()
    if not reason:
        return None
    block_pane_id = str(block.get('pane_id') or '').strip()
    session_pane_id = str(getattr(session, 'pane_id', '') or '').strip()
    if block_pane_id and session_pane_id and block_pane_id != session_pane_id:
        return None
    health = (
        PROVIDER_AUTH_REVOKED_RUNTIME_HEALTH
        if reason == 'provider_auth_revoked'
        else PROVIDER_RECOVERY_BLOCKED_RUNTIME_HEALTH
    )
    if not detail:
        detail = f'Provider recovery is blocked: {reason}; repair authentication and remount'
    return health, detail


def _resolve_pane(session, *, recover: bool) -> _PaneResolution:
    pane_id = str(getattr(session, 'pane_id', '') or '').strip()
    if not recover:
        return _PaneResolution(pane_id or None)
    ok, pane_or_err = ensure_provider_pane(session)
    if not ok:
        block = _session_recovery_block(session)
        if block is not None:
            return _PaneResolution(None, blocked_health=block[0], blocked_detail=block[1])
        return _PaneResolution(None)
    return _PaneResolution(str(pane_or_err or '').strip() or None)


def _patch_recovery_blocked_runtime(
    *,
    patch_runtime_state_fn,
    runtime,
    health: str,
    detail: str,
):
    if not callable(patch_runtime_state_fn):
        return runtime
    return patch_runtime_state_fn(
        runtime,
        state=AgentState.DEGRADED,
        health=health,
        active_pane_id=None,
        pane_state='dead',
        reconcile_state='blocked',
        last_failure_reason=detail,
        lifecycle_state='degraded',
    )


def _attach_healthy_runtime(
    *,
    attach_runtime_fn,
    agent_name: str,
    workspace_path: str,
    runtime,
    provider: str,
    facts,
    active_pane_id: str | None,
    slot_key: str | None,
    window_id: str | None,
    workspace_epoch: int | None,
    health: str = 'healthy',
) -> object:
    return attach_runtime_fn(
        agent_name=agent_name,
        workspace_path=workspace_path,
        backend_type=runtime.backend_type,
        pid=runtime.pid,
        runtime_ref=facts.runtime_ref or runtime.runtime_ref,
        session_ref=facts.session_ref or runtime.session_ref,
        health=health,
        provider=provider,
        runtime_root=facts.runtime_root,
        runtime_pid=facts.runtime_pid,
        terminal_backend=facts.terminal_backend,
        provider_runtime_backend_ref=facts.provider_runtime_backend_ref,
        namespace_ref=facts.namespace_ref,
        pane_ref=facts.pane_ref,
        namespace_restore_token_present=facts.namespace_restore_token_present,
        herdr_auto_restore_mode=facts.herdr_auto_restore_mode,
        herdr_agent_state_ref=facts.herdr_agent_state_ref,
        pane_id=facts.pane_id,
        active_pane_id=active_pane_id,
        pane_title_marker=facts.pane_title_marker,
        pane_state=facts.pane_state,
        tmux_socket_name=facts.tmux_socket_name,
        tmux_socket_path=facts.tmux_socket_path,
        session_file=facts.session_file,
        session_id=facts.session_id,
        slot_key=slot_key,
        window_id=window_id,
        workspace_epoch=workspace_epoch,
        binding_source=runtime.binding_source,
    )


def refresh_provider_binding(
    *,
    layout,
    registry,
    session_bindings,
    attach_runtime_fn,
    patch_runtime_state_fn=None,
    agent_name: str,
    recover: bool = False,
    omp_recovery: OmpWorkerRecovery | None = None,
):
    runtime = registry.get(agent_name)
    if runtime is None:
        return None
    if normalize_runtime_binding_source(runtime.binding_source) is RuntimeBindingSource.EXTERNAL_ATTACH:
        return runtime
    workspace_path = _workspace_path(runtime)
    if not workspace_path:
        return runtime
    spec = registry.spec_for(agent_name)
    binding = session_bindings.get(spec.provider)
    if binding is None:
        return runtime

    replacement_context = (
        resolve_project_slot_recovery_context(
            layout=layout,
            config=getattr(registry, '_config', None),
            runtime=runtime,
            agent_name=agent_name,
        )
        if recover
        else None
    )
    session = load_provider_session(binding, Path(workspace_path), agent_name)
    if session is None:
        return _attach_missing_session(
            attach_runtime_fn=attach_runtime_fn,
            agent_name=agent_name,
            workspace_path=workspace_path,
            runtime=runtime,
        )

    inject_project_slot_recovery_hints(session, replacement_context)
    # What an OMP Worker successor must be verified against is captured while its predecessor is provably
    # gone and before anything is respawned, never read back from the pane afterwards.
    recovery_intent = (
        omp_recovery.prepare(runtime, session)
        if recover and omp_recovery is not None and omp_recovery.applies(spec)
        else None
    )
    before = runtime
    if recovery_intent is not None:
        # From here until its proof nothing may show this pane healthy: not the respawn, not a monitor tick.
        runtime = omp_recovery.provisional(runtime, patch_runtime_state_fn)
    pane_resolution = _resolve_pane(session, recover=recover)
    if recover and pane_resolution.blocked_health is not None:
        return _patch_recovery_blocked_runtime(
            patch_runtime_state_fn=patch_runtime_state_fn,
            runtime=runtime,
            health=pane_resolution.blocked_health,
            detail=str(pane_resolution.blocked_detail or pane_resolution.blocked_health),
        )
    pane_id = pane_resolution.pane_id
    if recover and pane_id is None:
        return runtime if recovery_intent is None else omp_recovery.abandon(before, patch_runtime_state_fn)
    if pane_id is not None:
        relabel_project_slot_pane(
            pane_id=pane_id,
            context=replacement_context,
            session_id=_session_ccb_session_id(session),
        )
    facts = build_provider_runtime_facts(
        session,
        binding=binding,
        provider=spec.provider,
        pane_id_override=pane_id,
    )
    return _attach_healthy_runtime(
        attach_runtime_fn=attach_runtime_fn,
        agent_name=agent_name,
        workspace_path=workspace_path,
        runtime=runtime,
        provider=spec.provider,
        facts=facts,
        active_pane_id=pane_id,
        slot_key=(replacement_context.slot_key if replacement_context is not None else getattr(runtime, 'slot_key', None) or agent_name),
        window_id=(replacement_context.workspace_window_id if replacement_context is not None else getattr(runtime, 'window_id', None)),
        workspace_epoch=(
            replacement_context.workspace_epoch if replacement_context is not None else getattr(runtime, 'workspace_epoch', None)
        ),
        health=RUNTIME_RECOVERY_PROBING_HEALTH if recovery_intent is not None else 'healthy',
    )


def _session_ccb_session_id(session) -> str | None:
    text = str(getattr(session, 'ccb_session_id', '') or '').strip()
    if text:
        return text
    data = getattr(session, 'data', None)
    if isinstance(data, dict):
        text = str(data.get('ccb_session_id') or '').strip()
        if text:
            return text
    return None
