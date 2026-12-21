from __future__ import annotations

from dataclasses import dataclass
import json
from types import SimpleNamespace

from agents.config_loader import load_project_config
from agents.models import normalize_agent_name
from agents.store import AgentRuntimeStore
from ccbd import worker_lifecycle
from ccbd.services.dispatcher_runtime.residency_runtime import managed
from ccbd.start_flow_runtime.worker_sidecar import worker_sidecars

_PaneRef = tuple[str, str]


@dataclass(frozen=True)
class _WorkerRecord:
    """What names a worker of one agent: its launch sidecar, and the panes its other persisted records name."""

    provider: str | None
    sidecar_pane: _PaneRef | None
    persisted_panes: tuple[_PaneRef, ...]
    # A hibernation record or residency guard is kept, but nothing names the pane it belongs to.
    unlocated: bool


def unsettled_workers(context) -> dict[str, str]:
    """The agents whose worker-owned pane a graceful stop must leave alone, by reason.

    Only the lease holder can ask a worker to settle, so from this process a worker-owned
    pane that tmux still has is refused, never destroyed; one whose pane is gone holds nothing.
    A worker is named by today's config or by what it persisted, whichever is broader.
    """
    store = AgentRuntimeStore(context.paths)
    records = _worker_records(context, store)
    try:
        config = load_project_config(context.project.project_root).config
    except Exception:
        # The config cannot be read, so no policy applies: a project that holds worker evidence
        # is refused rather than guessed about; a legacy one without any is not.
        return {agent_name: 'config_invalid' for agent_name in sorted(records)}
    specs = {agent_name: config.agents[agent_name] for agent_name in config.agents}
    for agent_name, record in records.items():
        current = specs.get(agent_name)
        if record.provider and (current is None or getattr(current, 'provider', None) != record.provider):
            # The launch record names the provider whose pane has to be gated, whatever the config says now.
            specs[agent_name] = SimpleNamespace(provider=record.provider)
    # The daemon's registry as this process may read it. Old persisted records are absent
    # rather than fatal: a worker-owned pane is still refused on sight without one.
    registry = SimpleNamespace(
        list_known_agents=lambda: tuple(sorted(specs)),
        spec_for=lambda agent_name: specs[normalize_agent_name(agent_name)],
        get=store.load_best_effort,
    )
    workers = worker_lifecycle.source_for(context.paths, registry)
    unsettled: dict[str, str] = {}
    for agent_name in registry.list_known_agents():
        try:
            worker_lifecycle.settle(workers, agent_name)
        except worker_lifecycle.WorkerBusy as exc:
            unsettled[agent_name] = exc.reason
    for agent_name, record in records.items():
        # What a worker persisted outranks today's policy, which may have moved on.
        if agent_name in unsettled:
            continue
        sidecar_kept = record.sidecar_pane is not None and not worker_lifecycle._pane_absent(workers, agent_name)
        if sidecar_kept or _pane_in_doubt(record):
            unsettled[agent_name] = 'runtime_unknown'
    return unsettled


def _worker_records(context, store) -> dict[str, _WorkerRecord]:
    """Per agent, the worker evidence on disk: its launch sidecar, a hibernation record or a residency guard."""
    layout = context.paths
    records: dict[str, _WorkerRecord] = {}
    for worker in worker_sidecars(layout.ccb_dir, context.project.project_id):
        records[worker.agent_name] = _WorkerRecord(
            provider=worker.provider or None,
            sidecar_pane=_pane_ref(worker.socket_path, worker.pane_id),
            persisted_panes=(),
            unlocated=False,
        )
    for agent_name in _agent_dir_names(layout):
        agent_dir = layout.agent_dir(agent_name)
        binding = _hibernation_binding(agent_dir / 'hibernation.json')
        if binding is None and not _has_residency_guard(agent_dir):
            continue
        runtime = store.load_best_effort(agent_name)
        sidecar = records.get(agent_name)
        sidecar_pane = sidecar.sidecar_pane if sidecar is not None else None
        binding_pane = _pane_ref(binding.get('socket'), binding.get('pane')) if binding else None
        persisted = tuple(dict.fromkeys(ref for ref in (binding_pane, _registry_pane(runtime)) if ref))
        records[agent_name] = _WorkerRecord(
            provider=(sidecar.provider if sidecar is not None else None) or getattr(runtime, 'provider', None),
            sidecar_pane=sidecar_pane,
            persisted_panes=persisted,
            unlocated=not persisted and sidecar_pane is None,
        )
    return records


def _agent_dir_names(layout) -> list[str]:
    try:
        return sorted(child.name for child in layout.agents_dir.iterdir() if child.is_dir())
    except OSError:
        return []


def _hibernation_binding(path) -> dict | None:
    """The binding a hibernation record names: ``None`` when none is kept, ``{}`` when it names no pane."""
    if path.is_symlink():
        return {}
    try:
        record = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {}
    binding = record.get('binding') if isinstance(record, dict) else None
    return binding if isinstance(binding, dict) else {}


def _has_residency_guard(agent_dir) -> bool:
    """Whether any provider's state of the agent keeps a worker's residency guard, whatever the provider."""
    try:
        states = sorted((agent_dir / 'provider-state').iterdir())
    except OSError:
        return False
    return any((state / managed.GUARD_NAME).is_symlink() or (state / managed.GUARD_NAME).exists() for state in states)


def _registry_pane(runtime) -> _PaneRef | None:
    if runtime is None:
        return None
    return _pane_ref(getattr(runtime, 'tmux_socket_path', None), getattr(runtime, 'pane_id', None))


def _pane_ref(socket, pane) -> _PaneRef | None:
    if isinstance(socket, str) and socket and isinstance(pane, str) and pane.startswith('%'):
        return socket, pane
    return None


def _pane_in_doubt(record: _WorkerRecord) -> bool:
    """Whether the panes a worker's records name leave its state in doubt.

    A stale record alone never releases a worker: a pane that cannot be located, socket and
    pane identities that disagree, or a named pane that is not proven gone all keep the refusal.
    """
    named = {ref for ref in (record.sidecar_pane, *record.persisted_panes) if ref is not None}
    if record.unlocated or len(named) > 1:
        return True
    # The sidecar's own pane is judged by its launch record; every other pane by what names it.
    return any(
        not worker_lifecycle._pane_gone(*ref)
        for ref in record.persisted_panes
        if record.sidecar_pane is None or ref != record.sidecar_pane
    )


__all__ = ['unsettled_workers']
