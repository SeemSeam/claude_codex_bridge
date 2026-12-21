"""Which execution adapter serves a job: the Provider's ordinary one or its Agent's residency worker."""
from __future__ import annotations


def route_managed_execution(adapter):
    """The adapter itself, or one that also hands an Agent's jobs to its residency worker.

    Only a Provider with a verified worker driver is routed. The routed adapter still asks
    the dispatcher's residency coordinator for every single job, so an Agent that is not
    run by a worker keeps its ordinary adapter unchanged.
    """
    from provider_backends.residency.execution import ManagedExecutionAdapter, routable

    return ManagedExecutionAdapter(adapter) if routable(adapter.provider) else adapter


__all__ = ['route_managed_execution']
