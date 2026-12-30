"""Project-local handoff of a worker retired by graceful shutdown."""
from __future__ import annotations

import os


def handoff_path(layout, name, provider):
    return layout.agent_dir(name) / f'{provider}-worker-handoff.json'


def managed_guard(state_dir, worker_binding, checkpoint, *, required=True):
    """Verify the retired supervisor still owns exactly the handoff history."""
    from .native_pane import NativeConflict
    from .supervisor import Guard

    guard = Guard(str(state_dir), worker_binding['actor'], worker_binding['project_id'], worker_binding['signature'])
    record = guard.load()
    if record is None and not required:
        return None
    if record is None or record['phase'] != 'hibernated' or record['checkpoint'] != checkpoint:
        raise NativeConflict('guard_checkpoint_conflict')
    return guard.path


def retire_managed_guard(state_dir, worker_binding, checkpoint, *, required=True):
    guard = managed_guard(state_dir, worker_binding, checkpoint, required=required)
    if guard is not None:
        guard.unlink()
    # The parent handoff receipt can be removed only after the guard deletion
    # is durable, including when a retry follows an interrupted unlink.
    fd = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
