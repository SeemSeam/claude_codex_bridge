"""Where a routed execution adapter learns whether an Agent's jobs belong to a residency worker.

The dispatcher owns one residency coordinator and publishes one
:class:`ResidencyRoute` for it to the execution service (``bind_residency``).
The route answers two questions and nothing else: whether an Agent is run by a
non-interactive worker at all, and which control identity that worker has for
one job now. The lease generation is read again on every call, because a
replaced daemon answers under a new one while the worker keeps its task.
"""
from __future__ import annotations

import json
from pathlib import Path


class ResidencyRoute:
    """The dispatcher's residency coordinator as the execution side reads it.

    ``coordinator`` is any object exposing ``private_worker(agent_name)`` and
    ``worker_control(agent_name, job_id)``; a missing or failing method reads
    as "no worker", never as an ordinary pane for a selected Agent.
    """

    def __init__(self, coordinator, lease_path=None) -> None:
        self._coordinator = coordinator
        self._lease_path = None if lease_path is None else Path(lease_path)

    def private(self, agent_name: str) -> bool:
        """True when the Agent's pane is a worker that takes no interactive input."""
        try:
            return bool(self._coordinator.private_worker(agent_name))
        except Exception:
            return False

    def control(self, agent_name: str, job_id: str) -> dict | None:
        """Control identity of the worker that may take this job now; None for every other state."""
        try:
            control = self._coordinator.worker_control(agent_name, job_id)
        except Exception:
            return None
        return control if isinstance(control, dict) else None

    def generation(self) -> int | None:
        """The mounted daemon's current lease generation, or None when the lease cannot be read."""
        if self._lease_path is None:
            return None
        try:
            lease = json.loads(self._lease_path.read_bytes())
        except (OSError, ValueError):
            return None
        generation = lease.get('generation') if isinstance(lease, dict) else None
        return generation if type(generation) is int else None


__all__ = ['ResidencyRoute']
