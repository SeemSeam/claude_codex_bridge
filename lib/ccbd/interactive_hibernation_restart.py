"""Validate and carry a sealed native pane across full project stop and start."""
from __future__ import annotations

import os
from pathlib import Path
import re
from types import SimpleNamespace

from agents.models import AgentState
from ccbd.interactive_hibernation import record_path
from ccbd.services.dispatcher_runtime.residency_runtime.workers import _read, require
from provider_backends.residency import policy
from provider_backends.residency.native_pane import PROVIDERS, binding_for, exited
from provider_core.pathing import session_filename_for_agent
from provider_runtime.session_payload import build_provider_runtime_backend_ref, redacted_namespace_ref
from storage.atomic import atomic_write_json
from terminal_runtime.retained_frame import frame_rows, read_record

STOPPED_UNBOUND = ('pane_id', 'active_pane_id', 'tmux_socket_path', 'tmux_socket_name', 'runtime_ref', 'session_ref',
                   'session_file', 'runtime_pid', 'pid', 'runtime_root')


def identity(binding, spec):
    rt = binding.runtime
    return dict(project_id=rt.project_id, agent=rt.agent_name, provider=rt.provider, pane=rt.pane_id,
                socket=rt.tmux_socket_path, launch=binding.launch['ccb_session_id'],
                cwd=str(binding.cwd), signature=policy.signature(spec))


def mounted_binding(source, name):
    layout, registry = source._layout, source._registry
    rt = registry.get(name)
    require(rt, 'runtime_unknown')
    path = _sidecar_path(layout, name, rt.provider)
    _require_mounted(layout, rt, path)
    return binding_for(rt, _read(path), layout)


def _require_mounted(layout, rt, path, *, reattaching=False):
    # Reflow may observe a recycled pane id before the new namespace has
    # attached its placeholder. Keep the old bound pane id as authority
    # while separately proving the retained record and the new slot.
    active_pane_agrees = rt.active_pane_id == rt.pane_id or (
        reattaching and rt.active_pane_id is None and rt.pane_state in {'dead', 'missing', 'foreign'}
    )
    require(rt and rt.provider in PROVIDERS and rt.managed_by == 'ccbd' and rt.desired_state == 'mounted'
            and rt.terminal_backend == 'tmux' and rt.binding_source == 'provider-session'
            and rt.project_id == layout.project_id and rt.pane_id and rt.tmux_socket_path
            and active_pane_agrees and rt.runtime_ref == 'tmux:' + rt.pane_id, 'runtime_unknown')
    require(rt.session_file and Path(rt.session_file) == path, 'session_file_conflict')


def inspect_sleep(source, name):
    binding = mounted_binding(source, name)
    path = record_path(source._layout, name)
    saved = _sealed(path, binding, source._registry.spec_for(name))
    verify_sleeping_pane(binding, path, saved, stopping=True)
    return saved['checkpoint']


def verify_sleeping_pane(binding, path, saved, *, stopping=False):
    if saved.get('terminal_pid'):
        pid, dead, _, _ = binding.pane()
        require(not dead and pid == saved['terminal_pid'], 'frame_pane_changed')
        terminal = binding.terminal_status()
        require(terminal['phase'] == 'parked', 'frame_pane_changed')
        require(not stopping or not terminal['pending_input'], 'draft_pending')
    else:
        pid = binding.confirm_frame(path)
    require(pid == saved['sleep_pane_pid'], 'frame_pane_changed')


def restore_worker_sleep(source, name, *, context, command, plan, socket, pane, proves_pane, namespace_ref, list_panes):
    """Replace a retired worker with a sleeping ordinary native launch."""
    from dataclasses import replace

    from cli.services.runtime_launch_runtime.session_files import (
        build_session_file_payload, launch_session_id, pane_title_marker,
    )
    from provider_backends.residency.worker_handoff import handoff_path, managed_guard, retire_managed_guard

    layout, registry = source._layout, source._registry
    rt, spec = registry.get(name), registry.spec_for(name)
    provider = spec.provider
    require(rt and rt.provider == provider and provider in PROVIDERS and rt.project_id == layout.project_id,
            'runtime_unknown')
    if not getattr(spec, 'native_residency', False):
        return None
    receipt_path = handoff_path(layout, name, provider)
    try:
        receipt = read_record(receipt_path)
    except FileNotFoundError:
        return None
    require(not getattr(command, 'reset_context', False), 'reset_context_unsupported')
    sidecar_path = _sidecar_path(layout, name, provider)
    old_launch = _read(sidecar_path)
    state_dir = layout.agent_provider_state_dir(name, provider)
    guard_state = state_dir if provider != 'omp' else None
    guard_checkpoint = receipt.get('guard_checkpoint', receipt['checkpoint'])
    if guard_state is not None:
        require(guard_checkpoint['session_id'] == receipt['checkpoint']['session_id'], 'checkpoint_owner_changed')
    if old_launch.get(f'{provider}_native_residency') is True:
        # Sidecar publication is the commit point. A retry may still owe the
        # retired worker's guard cleanup and the registry's new pane binding.
        saved = read_record(record_path(layout, name))
        require(saved.get('handoff_from') == receipt['binding']['launch']
                and saved.get('checkpoint') == receipt['checkpoint'], 'checkpoint_owner_changed')
        attached = restore_sleep(source, name, socket=socket, pane=pane, proves_pane=proves_pane,
                                 namespace_ref=namespace_ref, list_panes=list_panes)
        if guard_state is not None:
            retire_managed_guard(guard_state, receipt['binding'], guard_checkpoint, required=False)
        receipt_path.unlink()
        return attached
    require(rt.state == AgentState.STOPPED and rt.desired_state == 'stopped'
            and not any(getattr(rt, field, None) for field in STOPPED_UNBOUND), 'old_worker_not_stopped')
    old = receipt['binding']
    cwd = Path(plan.workspace_path).resolve(strict=True)
    signature_key = 'omp_worker_signature' if provider == 'omp' else 'ccb_worker_signature'
    require(receipt.get('schema_version') == 1 and receipt.get('workspace') == rt.workspace_path == str(plan.workspace_path)
            and old.get('actor') == old_launch.get('agent_name') == name
            and old.get('project_id') == old_launch.get('ccb_project_id') == layout.project_id
            and old.get('launch') and old['launch'] == old_launch.get('ccb_session_id')
            and old.get('signature') and old['signature'] == old_launch.get(signature_key)
            and old.get('pane') == old_launch.get('pane_id')
            and old.get('socket') == old_launch.get('tmux_socket_path')
            and old.get('cwd') == old_launch.get('work_dir') == str(cwd)
            and old_launch.get('provider') == provider and old_launch.get('active') is not False
            and _pane_address(old['pane'], old['socket']), 'checkpoint_owner_changed')
    ancestry = [[old['owner'], old['born_at']]]
    require(all(type(value) is int and value > 0 for value in ancestry[0]) and exited(ancestry),
            'old_process_still_present')
    sealed = receipt['checkpoint']
    launcher, verified = _worker_handoff_provider(provider, sealed, cwd, state_dir)
    require(verified == sealed, 'history_changed')
    if guard_state is not None:
        managed_guard(guard_state, old, guard_checkpoint)
    frame_rows(receipt['frame'])

    path = record_path(layout, name)
    try:
        staged = read_record(path)
    except FileNotFoundError:
        staged = None
    launch_id = launch_session_id(name) if staged is None else staged['binding']['launch']
    if staged is not None:
        require(staged.get('handoff_from') == old['launch'] and staged.get('phase') == 'hibernated'
                and staged.get('checkpoint') == sealed and staged.get('frame') == receipt['frame']
                and staged.get('ancestry') == ancestry, 'checkpoint_owner_changed')
    placeholder = proves_pane(socket, pane)
    painter = (staged is not None and staged['binding']['socket'] == socket and staged['binding']['pane'] == pane
               and proves_pane(socket, pane, launch_id))
    require(placeholder or painter, 'placeholder_unproven')
    old_panes = list_panes(old['socket'])
    require(old_panes is not None, 'pane_conflict')
    if entry := old_panes.get(old['pane']):
        require(entry[2] != old['launch'] and (entry[1] not in ('', name)
                or (old['socket'], old['pane']) == (socket, pane)), 'old_pane_still_present')
    if staged is not None and (staged['binding']['socket'], staged['binding']['pane']) != (socket, pane):
        staged_panes = list_panes(staged['binding']['socket'])
        require(staged_panes is not None
                and all(row[2] != launch_id for row in staged_panes.values()), 'old_pane_still_present')

    runtime_dir = layout.agent_provider_runtime_dir(name, provider)
    initial = launcher.prepare_runtime(runtime_dir) if launcher.prepare_runtime is not None else {}
    prepared = launcher.prepare_launch_context(context, spec, plan, runtime_dir, {**initial, 'run_cwd': str(cwd)})
    prepared.update({
        'ccb_backend_impl': 'tmux',
        'ccb_backend_family': 'tmux-family',
        f'{provider}_resume_status': 'exact_session_ready',
        f'{provider}_resume_session_id': sealed['session_id'],
        f'{provider}_resume_session_path': sealed['session_path'],
        f'{provider}_resume_session_work_dir_norm': str(cwd),
        f'{provider}_resume_binding_source': 'retired_worker',
    })
    start_cmd = launcher.build_start_cmd(replace(command, restore=True), spec, runtime_dir, launch_id,
                                         prepared_state=prepared)
    if provider == 'opencode':
        require(prepared.get('opencode_session_id') == sealed['session_id'], 'exact_resume_unavailable')
    elif provider in {'codex', 'claude'}:
        require(prepared.get(f'{provider}_pane_terminal') is True, 'exact_resume_unavailable')
    else:
        require(prepared.get(f'{provider}_resume_status') == 'exact_session_selected', 'exact_resume_unavailable')
    title = pane_title_marker(context, spec)
    provider_payload = launcher.build_session_payload(context, spec, plan, runtime_dir, cwd, pane, title,
                                                      start_cmd, launch_id, prepared)
    launch = build_session_file_payload(
        context=context, spec=spec, plan=plan, runtime_dir=runtime_dir, run_cwd=cwd, pane_id=pane,
        tmux_socket_name=None, tmux_socket_path=socket, pane_title_marker=title, start_cmd=start_cmd,
        launch_session_id=launch_id, provider_payload=provider_payload, namespace_ref=namespace_ref,
    )
    new = _sidecar_binding(layout, rt, launch)
    new.restart_command(sealed)
    saved = dict(binding=identity(new, spec), ancestry=ancestry, checkpoint=sealed, frame=receipt['frame'],
                 runtime_instance_id=None, phase='hibernated', handoff_from=old['launch'])
    if staged is not None:
        require({**staged['binding'], 'pane': pane, 'socket': socket} == saved['binding'], 'checkpoint_owner_changed')
    if placeholder:
        atomic_write_json(path, saved)
        require(proves_pane(socket, pane), 'placeholder_unproven')
        new.replace_placeholder(path)
    saved['sleep_pane_pid'] = new.wait_for_frame(path)
    if new.uses_pane_terminal:
        saved['terminal_pid'] = saved['sleep_pane_pid']
    atomic_write_json(path, saved)
    atomic_write_json(sidecar_path, launch)
    if guard_state is not None:
        retire_managed_guard(guard_state, old, guard_checkpoint)
    receipt_path.unlink()
    return _attached(layout, rt, pane, launch_id, launched=True)


def _worker_handoff_provider(provider, sealed, cwd, state_dir):
    if provider == 'opencode':
        from provider_backends.opencode.interactive_residency import checkpoint
        from provider_backends.opencode.launcher import build_runtime_launcher

        current = checkpoint(state_dir / 'data', cwd, sealed['session_id'], database=sealed['session_path'])
        return build_runtime_launcher(), current
    if provider == 'codex':
        from provider_backends.codex.interactive_residency import checkpoint
        from provider_backends.codex.launcher import build_runtime_launcher

        current = checkpoint(state_dir / 'home' / 'sessions', cwd, sealed['session_id'], sealed['session_path'])
        return build_runtime_launcher(), current
    if provider == 'claude':
        from provider_backends.claude.interactive_residency import checkpoint
        from provider_backends.claude.launcher import build_runtime_launcher

        current = checkpoint(state_dir / 'home' / '.claude' / 'projects', cwd,
                             sealed['session_id'], sealed['session_path'])
        return build_runtime_launcher(), current
    if provider == 'omp':
        from provider_backends.omp.checkpoint import checkpoint
        from provider_backends.omp.launcher import build_runtime_launcher
    else:
        from provider_backends.pi.interactive_residency import checkpoint
        from provider_backends.pi.launcher import build_runtime_launcher
    return build_runtime_launcher(), checkpoint(sealed, work_dir=cwd, session_dir=state_dir / 'sessions')


def restore_sleep(source, name, *, socket, pane, proves_pane, namespace_ref, list_panes):
    layout, registry = source._layout, source._registry
    rt, spec = registry.get(name), registry.spec_for(name)
    require(rt and rt.provider == spec.provider and rt.provider in PROVIDERS
            and rt.project_id == layout.project_id, 'runtime_unknown')
    path = record_path(layout, name)
    sidecar_path = _sidecar_path(layout, name, rt.provider)
    launch = _read(sidecar_path)
    mounted = rt.desired_state == 'mounted'
    if mounted:
        _require_mounted(layout, rt, sidecar_path, reattaching=True)
    else:
        require(rt.state == AgentState.STOPPED and rt.desired_state == 'stopped'
                and not any(getattr(rt, field, None) for field in STOPPED_UNBOUND), 'interactive_hibernation_active')
    old = _sidecar_binding(layout, rt, launch)
    saved = _sealed(path, old, spec, rebind=True)
    candidates = [saved['binding']]
    if 'replacement_binding' in saved:
        candidates.append(saved['replacement_binding'])
    if mounted:
        require(any((item['socket'], item['pane']) == (rt.tmux_socket_path, rt.pane_id) for item in candidates),
                'checkpoint_owner_changed')

    moved = dict(launch, pane_id=pane, tmux_session=pane, tmux_socket_path=socket)
    for key in ('session_id', 'session_path'):
        moved[f'{rt.provider}_{key}'] = saved['checkpoint'][key]
    moved.pop('tmux_socket_name', None)
    moved.pop('pane_ref', None)
    moved['namespace_ref'] = redacted_namespace_ref(namespace_ref)
    moved['provider_runtime_backend_ref'] = build_provider_runtime_backend_ref(
        provider=rt.provider, agent_slug=name, backend_impl='tmux', namespace_ref=namespace_ref,
        pane_ref=None, managed_home=launch.get('managed_home'),
        completion_source_kind=launch.get('completion_source_kind'),
    )
    replacement = _sidecar_binding(layout, rt, moved)
    binding_id = identity(replacement, spec)
    proven_painter = binding_id in candidates and proves_pane(socket, pane, binding_id['launch'])
    if mounted and proven_painter and 'replacement_binding' not in saved:
        verify_sleeping_pane(replacement, path, saved)
        return _attached(layout, rt, pane, binding_id['launch'], launched=False)
    placeholder = proves_pane(socket, pane)
    require(proven_painter or placeholder, 'placeholder_unproven')
    for candidate in candidates:
        old_panes = list_panes(candidate['socket'])
        require(old_panes is not None, 'pane_conflict')
        entry = old_panes.get(candidate['pane'])
        if entry is not None and entry[1] in ('', name) and entry[2] in ('', candidate['launch']):
            at_destination = candidate['pane'] == pane and candidate['socket'] == socket
            require(at_destination and (proven_painter or placeholder), 'old_pane_still_present')

    if placeholder:
        # Keep both identities until the sidecar and the new pane agree.
        atomic_write_json(path, {**saved, 'binding': identity(old, spec), 'replacement_binding': binding_id})
        require(proves_pane(socket, pane), 'placeholder_unproven')
        replacement.replace_placeholder(path)
    painter_pid = replacement.wait_for_frame(path)
    atomic_write_json(sidecar_path, moved)
    saved = {**saved, 'binding': binding_id, 'sleep_pane_pid': painter_pid}
    saved.pop('replacement_binding', None)
    if replacement.uses_pane_terminal:
        saved['terminal_pid'] = painter_pid
    else:
        saved.pop('terminal_pid', None)
    atomic_write_json(path, saved)
    return _attached(layout, rt, pane, binding_id['launch'], launched=True)


def finalize_published_sleep(source, name):
    """Finish a rebind or legacy handoff when start reused its published pane."""
    from provider_backends.residency.worker_handoff import handoff_path

    path = record_path(source._layout, name)
    saved = read_record(path)
    replacement = saved.get('replacement_binding')
    spec = source._registry.spec_for(name)
    handoff = handoff_path(source._layout, name, spec.provider) if saved.get('handoff_from') else None
    pending_handoff = handoff is not None and os.path.lexists(handoff)
    if replacement is None and not pending_handoff:
        return
    binding = mounted_binding(source, name)
    saved = _sealed(path, binding, spec, rebind=replacement is not None)
    if replacement is not None:
        require(replacement == identity(binding, spec), 'checkpoint_owner_changed')
        painter = binding.confirm_frame(path)
        saved = {**saved, 'binding': replacement, 'sleep_pane_pid': painter}
        saved.pop('replacement_binding')
        if binding.uses_pane_terminal:
            saved['terminal_pid'] = painter
        else:
            saved.pop('terminal_pid', None)
        atomic_write_json(path, saved)
    if pending_handoff:
        _finish_published_handoff(source._layout, binding, saved, handoff)


def _finish_published_handoff(layout, binding, saved, path):
    from provider_backends.residency.worker_handoff import retire_managed_guard

    name, provider = binding.runtime.agent_name, binding.runtime.provider
    try:
        receipt = read_record(path)
    except FileNotFoundError:
        return
    old = receipt['binding']
    checkpoint = receipt['checkpoint']
    guard_checkpoint = receipt.get('guard_checkpoint', checkpoint)
    require(receipt.get('schema_version') == 1 and old.get('project_id') == layout.project_id
            and old.get('actor') == name and old.get('cwd') == str(binding.cwd)
            and old.get('launch') == saved['handoff_from'] and checkpoint == saved['checkpoint']
            and guard_checkpoint['session_id'] == checkpoint['session_id'], 'checkpoint_owner_changed')
    verify_sleeping_pane(binding, record_path(layout, name), saved)
    if provider != 'omp':
        state_dir = layout.agent_provider_state_dir(name, provider)
        retire_managed_guard(state_dir, old, guard_checkpoint, required=False)
    path.unlink()


def _attached(layout, rt, pane, launch_id, *, launched):
    from cli.services.provider_binding import resolve_agent_binding

    binding = resolve_agent_binding(provider=rt.provider, agent_name=rt.agent_name, workspace_path=rt.workspace_path,
                                    project_root=layout.project_root)
    require(binding and binding.pane_id == pane and binding.ccb_session_id == launch_id,
            'session_file_conflict')
    return SimpleNamespace(launched=launched, binding=binding)


def _sidecar_path(layout, name, provider):
    return layout.ccb_dir / session_filename_for_agent(provider, name)


def _sidecar_binding(layout, runtime, launch):
    pane, socket = launch.get('pane_id'), launch.get('tmux_socket_path')
    require(_pane_address(pane, socket), 'session_conflict')
    rt = SimpleNamespace(project_id=runtime.project_id, agent_name=runtime.agent_name, provider=runtime.provider,
                         workspace_path=runtime.workspace_path, pane_id=pane, tmux_socket_path=socket)
    return binding_for(rt, launch, layout)


def _sealed(path, binding, spec, *, rebind=False):
    saved = read_record(path)
    require(saved.get('phase') == 'hibernated', 'interactive_hibernation_active')
    current = identity(binding, spec)
    candidates = [saved.get('binding')]
    if rebind and 'replacement_binding' in saved:
        candidates.append(saved['replacement_binding'])
    require(current in candidates, 'checkpoint_owner_changed')
    require(all(isinstance(item, dict) and _pane_address(item.get('pane'), item.get('socket'))
                and {**item, 'socket': current['socket'], 'pane': current['pane']} == current for item in candidates),
            'checkpoint_owner_changed')
    frame = saved['frame']
    frame_rows(frame)
    require(frame['exit_format'] is None or isinstance(frame['exit_format'], str), 'frame_unavailable')
    require(isinstance(saved['ancestry'], list) and saved['ancestry'], 'pane_process_unknown')
    require(exited(saved['ancestry']), 'old_process_still_present')
    require(binding.checkpoint(saved['checkpoint']) == saved['checkpoint'], 'history_changed')
    binding.restart_command(saved['checkpoint'])
    return saved


def _pane_address(pane, socket):
    return (isinstance(pane, str) and re.fullmatch(r'%[0-9]+', pane)
            and isinstance(socket, str) and os.path.isabs(socket))
