"""Session sidecars and tmux identity of dedicated residency workers.

A worker pane is non-interactive: the supervisor running in it owns the agent's
native session and its exact history, so killing that pane is never an ordinary
cleanup. The sidecar its launch wrote names the pane (agent, launch, pane id,
tmux socket), and the live pane carries the same identity in its tmux options
only while it is still that launch. Both have to agree before a pane is treated
as a worker here. Nothing in this module talks to a worker.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path

# Session sidecar keys that only a worker launch writes.
_MANAGED_SIGNATURE_KEY = 'ccb_worker_signature'
_OMP_SIGNATURE_KEY = 'omp_worker_signature'
_SESSION_SUFFIX = '-session'


@dataclass(frozen=True)
class WorkerPane:
    """One worker launch, as its session sidecar names it."""

    agent_name: str
    provider: str
    launch: str
    pane_id: str
    socket_path: str | None
    omp: bool


def worker_sidecars(ccb_dir, project_id) -> tuple[WorkerPane, ...]:
    """The worker launches of this project that its session sidecars still declare."""
    try:
        entries = sorted(Path(ccb_dir).iterdir())
    except (OSError, TypeError, ValueError):
        return ()
    workers: list[WorkerPane] = []
    for entry in entries:
        if not (entry.name.startswith('.') and entry.name.endswith(_SESSION_SUFFIX)):
            continue
        worker = _worker(_read(entry), project_id)
        if worker is not None:
            workers.append(worker)
    return tuple(workers)


def pane_is_worker(record, worker: WorkerPane, *, project_id: str) -> bool:
    """The tmux identity of a live pane is exactly the launch the sidecar names."""
    return (
        record is not None
        and getattr(record, 'alive', False) is True
        and _text(record.agent_label) == worker.agent_name
        and _text(record.project_id) == project_id
        and _text(record.managed_by) == 'ccbd'
        and _text(record.ccb_session_id) == worker.launch
    )


def protected_worker_panes(
    workers: tuple[WorkerPane, ...],
    *,
    project_id: str,
    backend_factory,
    inspect_fn,
) -> dict[str | None, tuple[str, ...]]:
    """Worker panes per tmux socket that a sidecar names and tmux still confirms.

    This fails closed: a pane tmux cannot describe right now may still be the
    worker, so it is kept as well. Only a pane tmux describes with another
    identity is left to the caller's ordinary rules.
    """
    protected: dict[str | None, list[str]] = {}
    for worker in workers:
        try:
            record = inspect_fn(backend_factory(socket_path=worker.socket_path), worker.pane_id)
            confirmed = pane_is_worker(record, worker, project_id=project_id)
        except Exception:
            confirmed = True  # tmux could not answer: the pane may still be the worker, so it is kept
        if confirmed:
            protected.setdefault(worker.socket_path, []).append(worker.pane_id)
    return {socket: tuple(dict.fromkeys(panes)) for socket, panes in protected.items()}


def _read(path: Path) -> object:
    try:
        return json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None


def _worker(data, project_id) -> WorkerPane | None:
    if not isinstance(data, dict) or data.get('ccb_project_id') != project_id or data.get('active') is False:
        return None
    managed = bool(_text(data.get(_MANAGED_SIGNATURE_KEY)))
    omp = bool(_text(data.get(_OMP_SIGNATURE_KEY)))
    if not (managed or omp):
        return None
    pane_id = _text(data.get('pane_id'))
    agent_name = _text(data.get('agent_name'))
    launch = _text(data.get('ccb_session_id'))
    if not (pane_id.startswith('%') and agent_name and launch):
        return None
    return WorkerPane(
        agent_name=agent_name,
        provider=_text(data.get('provider')).lower(),
        launch=launch,
        pane_id=pane_id,
        socket_path=_text(data.get('tmux_socket_path')) or None,
        omp=omp and not managed,
    )


def _text(value) -> str:
    return str(value or '').strip()


__all__ = ['WorkerPane', 'pane_is_worker', 'protected_worker_panes', 'worker_sidecars']
