from __future__ import annotations

from ccbd.services.runtime_recovery_policy import (
    RUNTIME_RECOVERY_PROBING_HEALTH,
    herdr_auto_restore_mode,
    normalized_runtime_health,
    recovery_circuit_threshold,
    should_record_recovery_capability_block,
)
from ccbd.system import parse_utc_timestamp

from .recovery_context import build_recovery_context
from .recovery_transitions import (
    MAX_CONSECUTIVE_RECOVERY_ATTEMPTS,
    RECOVERY_STABILITY_WINDOW_S,
    SUCCESS_RUNTIME_HEALTHS,
    attempt_recovery_action,
    mark_recovery_blocked,
    mark_recovery_circuit_open,
    mark_recovery_failed,
    mark_recovery_missing,
    mark_recovery_probing,
    mark_recovery_succeeded,
    release_omp_recovery,
    settle_omp_recovery,
    start_recovery,
)

# How long the first verification after a respawn waits for the successor's control endpoint. Every later
# attempt asks once: a successor that long outlived its respawn has had its time.
OMP_WORKER_VERIFY_WAIT_S = 5.0


def recover_runtime(
    *,
    project_id: str,
    agent_name: str,
    runtime,
    registry,
    runtime_service,
    remount_project_fn,
    clock,
    event_store,
    align_runtime_authority_fn,
    upsert_if_changed_fn,
    is_in_backoff_window_fn,
    should_reflow_project_namespace_fn,
) -> str:
    ctx = build_recovery_context(
        project_id=project_id,
        agent_name=agent_name,
        runtime=runtime,
        registry=registry,
        runtime_service=runtime_service,
        remount_project_fn=remount_project_fn,
        clock=clock,
        event_store=event_store,
        align_runtime_authority_fn=align_runtime_authority_fn,
        upsert_if_changed_fn=upsert_if_changed_fn,
        is_in_backoff_window_fn=is_in_backoff_window_fn,
        should_reflow_project_namespace_fn=should_reflow_project_namespace_fn,
    )
    attempted_at = ctx.clock()
    prior_health = normalized_runtime_health(ctx.runtime) or ctx.runtime.health
    if should_record_recovery_capability_block(ctx.runtime):
        mode = herdr_auto_restore_mode(ctx.runtime)
        release_omp_recovery(ctx)
        return mark_recovery_blocked(
            ctx,
            runtime=ctx.runtime,
            occurred_at=attempted_at,
            prior_health=prior_health,
            reason=f'herdr-auto-restore-{mode}-not-recovery-capable',
        )
    if _recovery_probe_active(ctx.runtime):
        proof = _omp_recovery_proof(ctx, ctx.runtime)
        if proof is not None:
            return settle_omp_recovery(
                ctx,
                refreshed=ctx.runtime,
                proof=proof,
                attempted_at=attempted_at,
                prior_health=prior_health,
                restart_count=ctx.runtime.restart_count,
                recovery_failure_count=ctx.runtime.recovery_failure_count,
                attempted=False,
            )
        if _omp_worker_provisional(ctx.runtime):
            return _block_unverified_successor(ctx, ctx.runtime, attempted_at, prior_health)
        if _recovery_probe_stable(ctx.runtime, now=attempted_at):
            return mark_recovery_succeeded(
                ctx,
                refreshed=ctx.runtime,
                attempted_at=attempted_at,
                restart_count=ctx.runtime.restart_count,
                prior_health=prior_health,
                next_health='healthy',
            )
        if normalized_runtime_health(ctx.runtime) in {
            RUNTIME_RECOVERY_PROBING_HEALTH,
            *SUCCESS_RUNTIME_HEALTHS,
        }:
            return ctx.runtime.health
    recovery_failure_count = _recovery_failure_count(ctx.runtime, now=attempted_at)
    if recovery_failure_count >= recovery_circuit_threshold(
        ctx.runtime,
        default=MAX_CONSECUTIVE_RECOVERY_ATTEMPTS,
    ):
        release_omp_recovery(ctx)
        return mark_recovery_circuit_open(
            ctx,
            runtime=ctx.runtime,
            occurred_at=attempted_at,
            restart_count=ctx.runtime.restart_count,
            recovery_failure_count=recovery_failure_count,
            prior_health=prior_health,
            reason=ctx.runtime.last_failure_reason or prior_health or 'recover-failed',
        )
    if ctx.is_in_backoff_window_fn(ctx.runtime, now=attempted_at):
        return ctx.runtime.health
    recovering = start_recovery(
        ctx,
        attempted_at=attempted_at,
        prior_health=prior_health,
    )
    restart_count = recovering.restart_count + 1
    recovery_failure_count += 1

    try:
        refreshed, failure_reason = attempt_recovery_action(ctx, recovering=recovering)
    except Exception as exc:
        refreshed = ctx.registry.get(ctx.agent_name) or recovering
        failure_reason = f'{type(exc).__name__}: {exc}'

    if refreshed is None:
        release_omp_recovery(ctx)
        return mark_recovery_missing(
            ctx,
            recovering=recovering,
            attempted_at=attempted_at,
            restart_count=restart_count,
            recovery_failure_count=recovery_failure_count,
            prior_health=prior_health,
        )

    refreshed = ctx.align_runtime_authority_fn(refreshed)
    proof = _omp_recovery_proof(ctx, refreshed, wait_s=OMP_WORKER_VERIFY_WAIT_S)
    if proof is not None:
        return settle_omp_recovery(
            ctx,
            refreshed=refreshed,
            proof=proof,
            attempted_at=attempted_at,
            prior_health=prior_health,
            restart_count=restart_count,
            recovery_failure_count=recovery_failure_count,
            attempted=True,
        )
    if _omp_worker_provisional(refreshed):
        return _block_unverified_successor(ctx, refreshed, attempted_at, prior_health,
                                           restart_count=restart_count, recovery_failure_count=recovery_failure_count)
    next_health = normalized_runtime_health(refreshed) or refreshed.health
    if next_health in SUCCESS_RUNTIME_HEALTHS:
        return mark_recovery_probing(
            ctx,
            refreshed=refreshed,
            attempted_at=attempted_at,
            restart_count=restart_count,
            recovery_failure_count=recovery_failure_count,
            prior_health=prior_health,
            failure_reason=failure_reason,
        )

    return mark_recovery_failed(
        ctx,
        refreshed=refreshed,
        attempted_at=attempted_at,
        restart_count=restart_count,
        recovery_failure_count=recovery_failure_count,
        prior_health=prior_health,
        next_health=next_health,
        failure_reason=failure_reason,
    )


def _block_unverified_successor(ctx, runtime, attempted_at, prior_health, **counts):
    release_omp_recovery(ctx)
    return mark_recovery_blocked(
        ctx, runtime=runtime, occurred_at=attempted_at, prior_health=prior_health,
        reason='OMP Worker successor unverified: no retained recovery covers it', **counts,
    )


def _omp_recovery_proof(ctx, runtime, *, wait_s: float = 0.0):
    """The proof of this runtime's retained OMP Worker recovery, or ``None`` when nothing is retained for it."""
    prove = getattr(ctx.runtime_service, 'omp_recovery_proof', None)
    return prove(runtime, wait_s=wait_s) if callable(prove) else None


def _omp_worker_provisional(runtime) -> bool:
    from ccbd.services.runtime_runtime.refresh import is_provisional

    return is_provisional(runtime)


def _recovery_failure_count(runtime, *, now: str) -> int:
    """Consecutive unstable attempts so far.

    A success over a verified OMP Worker successor keeps its count, so a crash soon after is a repeat.
    One that follows a runtime steady for the whole stability window is a first attempt again.
    """
    count = int(getattr(runtime, 'recovery_failure_count', 0) or 0)
    if (
        count
        and str(getattr(runtime, 'provider', '') or '') == 'omp'
        and _steady_for(runtime, now) >= RECOVERY_STABILITY_WINDOW_S
    ):
        return 0
    return count


def _steady_for(runtime, now: str) -> float:
    """Seconds since this runtime's last recovery succeeded with nothing failing since; ``0.0`` otherwise.

    A crash leaves the row degraded without recording a failure: supervision relabels a steady row it finds
    degraded before recovering it. Only a success leaves attempts counted and no failure recorded.
    """
    if (
        str(getattr(runtime, 'reconcile_state', '') or '').strip() not in {'steady', 'degraded'}
        or str(getattr(runtime, 'last_failure_reason', '') or '').strip()
    ):
        return 0.0
    settled_at = str(getattr(runtime, 'last_reconcile_at', '') or '').strip()
    if not settled_at:
        return 0.0
    try:
        return max(0.0, (parse_utc_timestamp(now) - parse_utc_timestamp(settled_at)).total_seconds())
    except Exception:
        return 0.0


def _recovery_probe_active(runtime) -> bool:
    return str(getattr(runtime, 'reconcile_state', '') or '').strip() == 'probing'


def _recovery_probe_stable(runtime, *, now: str) -> bool:
    if not _recovery_probe_active(runtime):
        return False
    if normalized_runtime_health(runtime) not in {
        RUNTIME_RECOVERY_PROBING_HEALTH,
        *SUCCESS_RUNTIME_HEALTHS,
    }:
        return False
    attempted_at = str(getattr(runtime, 'last_reconcile_at', '') or '').strip()
    observed_at = str(getattr(runtime, 'last_seen_at', '') or '').strip()
    if not attempted_at or not observed_at:
        return False
    try:
        attempted = parse_utc_timestamp(attempted_at)
        observed = parse_utc_timestamp(observed_at)
        checked = parse_utc_timestamp(now)
    except Exception:
        return False
    return (
        observed > attempted
        and checked >= attempted
        and (checked - attempted).total_seconds() >= RECOVERY_STABILITY_WINDOW_S
    )
