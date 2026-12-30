from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from agents.models import AgentState
from agents.store import AgentRuntimeStore
from ccbd import worker_lifecycle
from ccbd.api_models import JobStatus, TargetKind
from cli.services.tmux_cleanup_history import TmuxCleanupHistoryStore
from cli.services.tmux_project_cleanup import cleanup_project_tmux_orphans_by_socket
from provider_backends.codex.runtime_artifacts import cleanup_codex_app_server_shutdown_artifacts
from provider_runtime.helper_manifest import clear_helper_manifest
from terminal_runtime.tmux import normalize_socket_name

from .models import StopAllExecution, StopAllSummary
from .pid_cleanup import collect_pid_candidates, terminate_runtime_pids
from .runtime_records import best_effort_runtime, extra_agent_dir_names
from .tmux_cleanup import cleanup_stop_tmux_orphans

# A task the dispatcher itself still holds for a worker: claimed, executing or delivering.
TASK_IN_FLIGHT = 'task_in_flight'


def gate_workers(
    *,
    paths,
    registry,
    dispatcher=None,
) -> tuple[tuple[worker_lifecycle.SettledWorker, ...], dict[str, str]]:
    """The gate of a graceful stop: every worker settles, or none of them is touched.

    A worker whose task the dispatcher's own ledger still holds, claimed, executing or
    delivering, is named ``task_in_flight`` before it is asked anything: its binding refuses a
    busy runtime as unknown, and that would hide what keeps the worker. Every other worker is
    asked what ``settle`` would find, and nothing else; one that must be left alone is named by
    its reason, and that is the whole answer. Only when all of them may settle is each asked to
    close its native child. The daemon record of a settled worker is kept until its pane is
    destroyed: ``SettledWorker.drop_record``.

    ``dispatcher`` is the daemon's own when the caller holds it; a caller with only the
    project's paths and registry gets no dispatcher accounting.
    """
    workers = dispatcher if dispatcher is not None else worker_lifecycle.source_for(paths, registry)
    configured_agent_names = tuple(registry.list_known_agents())
    agent_names = (*configured_agent_names, *extra_agent_dir_names(paths, configured_agent_names))
    unsettled: dict[str, str] = {}
    for agent_name in agent_names:
        if task_in_flight(dispatcher, agent_name) and worker_lifecycle.owned(workers, agent_name):
            unsettled[agent_name] = TASK_IN_FLIGHT
            continue
        try:
            worker_lifecycle.inspect(workers, agent_name, project_stop=True)
        except worker_lifecycle.WorkerBusy as exc:
            unsettled[agent_name] = exc.reason
    if unsettled:
        return (), unsettled
    settled: list[worker_lifecycle.SettledWorker] = []
    for agent_name in agent_names:
        try:
            worker = worker_lifecycle.settle(workers, agent_name, defer_record_drop=True, project_stop=True)
        except worker_lifecycle.WorkerBusy as exc:
            # A worker the first pass admitted declined to close. The workers that did close
            # keep their records: their panes are not destroyed after this.
            return (), {agent_name: exc.reason}
        if worker is not None:
            settled.append(worker)
    return tuple(settled), {}


def task_in_flight(dispatcher, agent_name: str) -> bool:
    """Whether the dispatcher itself still holds a task of the agent: claimed, executing or delivering.

    A worker's answer describes its native session at that moment; between transitions of one
    task that session is idle. Whether a task is still open is the dispatcher's own accounting.
    """
    if dispatcher is None:
        return False
    state = getattr(dispatcher, '_state', None)
    if state is not None and state.active_job_for(TargetKind.AGENT, agent_name):
        return True
    job_store = getattr(dispatcher, '_job_store', None)
    if job_store is not None:
        # The job log is append-only, so a finished job keeps the record that once said it was
        # running. Its last record is its state, read here the way the dispatcher rebuilds its own.
        latest_by_job: dict[str, object] = {}
        for record in job_store.list_agent(agent_name):
            latest_by_job[record.job_id] = record
        if any(record.status is JobStatus.RUNNING for record in latest_by_job.values()):
            return True
    service = getattr(dispatcher, '_execution_service', None)
    if service is None:
        return False
    for attr in ('_starting', '_polling', '_active', '_pending_replays'):
        for job_id in tuple(getattr(service, attr, ())):
            job = dispatcher.get(job_id)
            if job is not None and job.agent_name == agent_name:
                return True
    return False


def refused_stop(*, project_id: str, paths, unsettled: dict[str, str]) -> StopAllExecution:
    """A graceful stop a worker refused: nothing was stopped, and nothing of the project may be destroyed."""
    return StopAllExecution(
        summary=StopAllSummary(
            project_id=project_id,
            state=worker_lifecycle.WORKER_NOT_SETTLED,
            socket_path=str(paths.ccbd_socket_path),
            forced=False,
            unsettled_workers=tuple(
                {'agent_name': agent_name, 'reason': reason} for agent_name, reason in sorted(unsettled.items())
            ),
        ),
        stopped_agents=(),
        actions_taken=(
            *(f'{worker_lifecycle.WORKER_NOT_SETTLED}:{agent_name}:{reason}' for agent_name, reason in sorted(unsettled.items())),
            f'destroy_namespace:skipped:{worker_lifecycle.WORKER_NOT_SETTLED}',
        ),
        cleanup_summaries=(),
        deferred_actions=(),
    )


def stop_all_project(
    *,
    project_root: Path,
    project_id: str,
    paths,
    registry,
    project_namespace,
    clock,
    force: bool,
    settled_workers: tuple[worker_lifecycle.SettledWorker, ...] | None = None,
    cleanup_project_tmux_orphans_by_socket_fn=cleanup_project_tmux_orphans_by_socket,
    tmux_cleanup_history_store_cls=TmuxCleanupHistoryStore,
) -> StopAllExecution:
    """Stop the project. A graceful stop settles its workers first and refuses while one cannot settle.

    ``settled_workers`` is what :func:`gate_workers` settled before anything was destroyed, when
    the caller ran the gate itself; otherwise a graceful stop runs it here. A forced stop is the
    explicit request to tear everything down and asks no worker.
    """
    if not force:
        if settled_workers is None:
            settled_workers, unsettled = gate_workers(paths=paths, registry=registry)
            if unsettled:
                return refused_stop(project_id=project_id, paths=paths, unsettled=unsettled)
        # Every worker holds no child. The daemon records of their bindings go once their panes
        # are surely gone: with the namespace when its destruction is deferred, never after a failure.
        drop_records = tuple(worker.drop_record for worker in settled_workers if worker.drop_record is not None)
    else:
        drop_records = ()

    tmux_sockets: set[str | None] = set()
    pid_candidates: dict[int, list[Path]] = {}
    stopped_agents: list[str] = []
    runtime_store = AgentRuntimeStore(paths)
    configured_agent_names = tuple(registry.list_known_agents())
    extra_agent_names = extra_agent_dir_names(paths, configured_agent_names)
    actions_taken: list[str] = [
        f'worker_settled:{worker.agent_name}:{worker.phase}' for worker in settled_workers or ()
    ] if not force else []
    deferred_actions = []
    codex_runtime_dirs: list[Path] = []

    for agent_name in (*configured_agent_names, *extra_agent_names):
        runtime = best_effort_runtime(
            agent_name=agent_name,
            configured_agent_names=configured_agent_names,
            registry=registry,
            runtime_store=runtime_store,
        )
        if str(getattr(runtime, 'provider', '') or '').strip().lower() == 'codex':
            codex_runtime_dirs.append(paths.agent_dir(agent_name) / 'provider-runtime' / 'codex')
        socket_name = _tmux_socket_name(runtime)
        if socket_name is not None:
            tmux_sockets.add(socket_name)
        for pid, sources in collect_pid_candidates(
            paths.agent_dir(agent_name),
            runtime=runtime,
            fallback_to_agent_dir=force,
        ).items():
            pid_candidates.setdefault(pid, []).extend(sources)
        if runtime is None or agent_name not in configured_agent_names:
            continue
        registry.upsert_authority(
            replace(
                runtime,
                state=AgentState.STOPPED,
                pid=None,
                runtime_ref=None,
                session_ref=None,
                queue_depth=0,
                socket_path=None,
                health='stopped',
                runtime_pid=None,
                runtime_root=None,
                pane_id=None,
                active_pane_id=None,
                pane_title_marker=None,
                pane_state=None,
                tmux_socket_name=None,
                tmux_socket_path=None,
                session_file=None,
                session_id=None,
                lifecycle_state='stopped',
                desired_state='stopped',
                reconcile_state='stopped',
                last_failure_reason=None,
            )
        )
        stopped_agents.append(agent_name)
        actions_taken.append(f'mark_runtime_stopped:{agent_name}')

    if project_namespace is not None:
        def _destroy_namespace() -> None:
            project_namespace.destroy(reason='stop_all', force=force)
            # The namespace took the panes with it; only now do their bindings' records go.
            for drop in drop_records:
                drop()

        deferred_actions.append(_destroy_namespace)
        actions_taken.append('destroy_namespace:deferred')

    cleanup_summaries = cleanup_stop_tmux_orphans(
        project_id=project_id,
        paths=paths,
        tmux_sockets=tmux_sockets,
        clock=clock,
        actions_taken=actions_taken,
        cleanup_project_tmux_orphans_by_socket_fn=cleanup_project_tmux_orphans_by_socket_fn,
        tmux_cleanup_history_store_cls=tmux_cleanup_history_store_cls,
    )
    terminate_runtime_pids(project_root=project_root, pid_candidates=pid_candidates)
    cleaned_codex_artifacts = sum(
        len(cleanup_codex_app_server_shutdown_artifacts(runtime_dir))
        for runtime_dir in codex_runtime_dirs
    )
    if codex_runtime_dirs:
        actions_taken.append(f'cleanup_codex_app_server_artifacts:{cleaned_codex_artifacts}')
    for agent_name in (*configured_agent_names, *extra_agent_names):
        clear_helper_manifest(paths.agent_helper_path(agent_name))
    actions_taken.append(f'terminate_runtime_pids:{len(pid_candidates)}')
    if project_namespace is None:
        # The panes went with the cleanup above, so their bindings' records follow.
        for drop in drop_records:
            drop()
    summary = StopAllSummary(
        project_id=project_id,
        state='unmounted',
        socket_path=str(paths.ccbd_socket_path),
        forced=force,
        stopped_agents=tuple(stopped_agents),
        cleanup_summaries=cleanup_summaries,
        settled_workers=tuple(worker.to_record() for worker in settled_workers or ()),
    )
    return StopAllExecution(
        summary=summary,
        stopped_agents=tuple(stopped_agents),
        actions_taken=tuple(actions_taken),
        cleanup_summaries=cleanup_summaries,
        deferred_actions=tuple(deferred_actions),
    )


def _tmux_socket_name(runtime) -> str | None:
    """The tmux server of a runtime that names it by socket only."""
    if (
        runtime is None
        or not str(runtime.runtime_ref or '').startswith('tmux:')
        or getattr(runtime, 'tmux_socket_path', None) is not None
    ):
        return None
    return normalize_socket_name(runtime.tmux_socket_name)


__all__ = ['gate_workers', 'refused_stop', 'stop_all_project', 'task_in_flight']
