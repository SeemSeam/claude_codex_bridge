from __future__ import annotations

from ccbd.interactive_hibernation import retained
from ccbd.system import utc_now

from .cmd_slot import reconcile_cmd_slot
from .loop_actions import ensure_agent_mounted, recover_agent_runtime
from .loop_context import build_runtime_supervision_context
from .loop_runtime import (
    resolved_runtime,
    runtime_requires_mount,
    runtime_requires_mount_from_foreign_pane,
    runtime_requires_recovery,
)
from .store import SupervisionEventStore


class RuntimeSupervisionLoop:
    def __init__(
        self,
        *,
        project_id: str,
        layout,
        config,
        registry,
        runtime_service,
        mount_agent_fn=None,
        remount_project_fn=None,
        clock=utc_now,
        generation_getter=None,
        event_store: SupervisionEventStore | None = None,
        mount_missing_runtime_fn=None,
        supervision_suspended_fn=None,
    ) -> None:
        self._ctx = build_runtime_supervision_context(
            project_id=project_id,
            layout=layout,
            config=config,
            registry=registry,
            runtime_service=runtime_service,
            mount_agent_fn=mount_agent_fn,
            remount_project_fn=remount_project_fn,
            clock=clock,
            generation_getter=generation_getter,
            event_store=event_store,
            mount_missing_runtime_fn=mount_missing_runtime_fn,
            supervision_suspended_fn=supervision_suspended_fn,
        )

    def reconcile_once(self) -> dict[str, str]:
        statuses: dict[str, str] = {}
        if self._ctx.supervision_suspended_fn():
            for agent_name in self._ctx.config.agents:
                statuses[agent_name] = 'suspended'
            return statuses
        reconcile_cmd_slot(self._ctx)
        for agent_name in self._ctx.config.agents:
            statuses[agent_name] = self._reconcile_agent(agent_name)
        return statuses

    def _reconcile_agent(self, agent_name: str) -> str:
        if retained(self._ctx.layout, agent_name):
            return 'hibernated'
        runtime = resolved_runtime(self._ctx, agent_name)
        if runtime is None:
            if not self._ctx.mount_missing_runtime_fn(agent_name):
                return 'unmounted'
            return ensure_agent_mounted(self._ctx, agent_name, runtime=None)
        if runtime_requires_mount(runtime):
            return ensure_agent_mounted(self._ctx, agent_name, runtime=runtime)
        if runtime_requires_mount_from_foreign_pane(self._ctx, runtime):
            return ensure_agent_mounted(self._ctx, agent_name, runtime=runtime)
        if not runtime_requires_recovery(self._ctx, runtime):
            return runtime.health
        return recover_agent_runtime(self._ctx, agent_name, runtime=runtime)


__all__ = ['RuntimeSupervisionLoop']
