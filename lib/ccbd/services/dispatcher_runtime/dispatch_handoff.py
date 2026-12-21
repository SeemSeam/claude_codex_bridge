"""Dispatcher-side reads of durable provider handoff evidence."""
from __future__ import annotations

from provider_execution.dispatch_handoff import DispatchHandoffEvidence, handoff_evidence_of


def dispatch_handoff_evidence_for(dispatcher, job_id: str) -> DispatchHandoffEvidence | None:
    """Durable handoff evidence for a job, or None when nothing is recorded.

    Reads through the execution service so in-process callers see the record
    a restart would see. Services without that reader (test doubles) fall
    back to the state store itself.
    """
    execution = getattr(dispatcher, '_execution_service', None)
    if execution is None:
        return None
    reader = getattr(execution, 'dispatch_handoff_evidence', None)
    if callable(reader):
        return reader(job_id)
    state_store = getattr(execution, '_state_store', None)
    if state_store is None:
        return None
    persisted = state_store.load(job_id)
    return None if persisted is None else handoff_evidence_of(persisted)


__all__ = ['dispatch_handoff_evidence_for']
