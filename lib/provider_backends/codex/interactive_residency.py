"""Native Codex pane checkpoints with a generation-owned app-server."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from time import monotonic
from uuid import UUID

from provider_backends.codex.app_server_followup import _UnixWebSocket
from provider_backends.codex.bridge_runtime.app_server import _read_pid_owner
from provider_backends.codex.native_pane_process import OWNER_NAME
from provider_backends.codex.runtime_artifacts import codex_runtime_artifact_layout
from provider_backends.residency.frontend_pane import FrontendPane
from provider_backends.residency.native_pane import _require
from provider_backends.residency.transport import peer, process
from provider_core.caller_env import export_env_clause
from resource_usage.linux import LinuxSource
from terminal_runtime.retained_frame import read_record


class InteractiveCodex(FrontendPane):
    def __init__(self, runtime, launch, layout):
        super().__init__(runtime, launch, layout)
        self.sessions_root = Path(launch['codex_session_root'])
        _require(self.sessions_root.resolve().is_relative_to(layout.agent_provider_state_dir(runtime.agent_name, 'codex')),
                 'session_conflict')
        self.artifacts = codex_runtime_artifact_layout(self.runtime_dir)
        self.app_server = launch.get('codex_native_app_server') is True
        if self.app_server:
            _require(launch.get('codex_app_server_socket') == str(self.artifacts.app_server_socket), 'session_conflict')

    def frontend_ancestry(self, terminal, root):
        if not self.app_server:
            return super().frontend_ancestry(terminal, root)
        owner = terminal['child']
        try:
            state = read_record(self.runtime_dir / OWNER_NAME)
        except FileNotFoundError:
            _require(False, 'editor_unavailable')
        _require(state.get('owner') == owner and state.get('generation') == terminal['generation'], 'editor_unavailable')
        tui = state['tui']
        server = _read_pid_owner(self.artifacts.app_server_pid)
        _require(server is not None, 'editor_unavailable')
        source = LinuxSource()
        _require(set(source.children(owner)) == {tui, server.pid}, 'pane_process_unknown')
        if terminal['phase'] != 'waking':
            # Sleep must prove the provider can exit without interrupting work.
            # An auxiliary startup process does not change the waking editor's identity.
            _require(not _has_live_children(source, tui) and not _has_live_children(source, server.pid),
                     'background_work')
        members = [source.info(pid) for pid in (tui, owner, root)]
        _require(members[0].ppid == owner and members[1].ppid == root
                 and source.info(server.pid).ppid == owner
                 and source.children(root) == [owner], 'pane_process_unknown')
        return [[info.pid, info.start] for info in members]

    def observe_session(self, terminal):
        sid = self.launch['codex_resume_id']
        _require(str(UUID(sid)) == sid, 'session_conflict')
        # A loaded thread can outlive the editor's selection, for example after
        # /new. The title comes from the current native TUI, not its app-server.
        selected = terminal['child_title']
        _require(selected, 'editor_unavailable')
        # Codex 0.175.0 limits a title item to 32 characters. The full
        # UUID is validated independently against the private rollout.
        _require(selected in {sid, sid[:29] + '...'},
                 'editor_unavailable' if terminal['phase'] == 'waking' else 'session_conflict')
        if not self.app_server:
            candidates = list(self.sessions_root.glob(f'*/*/*/rollout-*-{sid}.jsonl'))
            _require(len(candidates) == 1, 'editor_unavailable')
            path = _rollout(self.sessions_root, str(candidates[0]), sid)
            _, active = _inspect_rollout(self.sessions_root, self.cwd, sid, str(path))
            return self._observation(sid, path, active)
        with _UnixWebSocket(self.artifacts.app_server_socket, timeout_s=1.5) as client:
            owner = _read_pid_owner(self.artifacts.app_server_pid)
            _require(owner is not None and peer(client._require_socket()) == owner.pid, 'pane_process_unknown')
            _rpc(client, 'initialize', {'clientInfo': {'name': 'ccb-residency', 'version': '1'}})
            client.send_json({'method': 'initialized', 'params': {}})
            loaded = _rpc(client, 'thread/loaded/list', {})
            _require(sid in loaded['data'] and not loaded.get('nextCursor'), 'editor_unavailable')
            thread = _rpc(client, 'thread/read', {'threadId': sid})['thread']
            for other_id in loaded['data']:
                if other_id == sid:
                    continue
                _require(selected == sid or not other_id.startswith(sid[:29]), 'session_conflict')
                other = _rpc(client, 'thread/read', {'threadId': other_id})['thread']
                _require(other['id'] == other_id and other['path'] is None
                         and other['status']['type'] == 'idle', 'background_work')
        _require(sid == thread['id'] and Path(thread['cwd']).resolve() == self.cwd, 'session_conflict')
        path = _rollout(self.sessions_root, thread['path'], sid)
        return self._observation(sid, path, thread['status']['type'] != 'idle')

    @staticmethod
    def _observation(sid, path, active):
        return (dict(session_id=sid, session_path=str(path), leaf_id=sid, branch_generation=sid),
                active, path.stat().st_mtime_ns)

    def checkpoint(self, probe):
        return checkpoint(self.sessions_root, self.cwd, probe['session_id'], probe['session_path'])

    def _native_command(self, saved):
        from provider_backends.codex.launcher_runtime.command_runtime.service import _inherited_api_env
        from provider_profiles import load_resolved_provider_profile, provider_api_env_keys

        invocation = self.launch.get('codex_native_invocation')
        _require(invocation and self.launch.get('codex_resume_id') == saved['session_id'], 'exact_resume_unavailable')
        profile = load_resolved_provider_profile(self.runtime_dir)
        env = dict(self.launch['codex_native_env'])
        api = {**_inherited_api_env(profile=profile), **(profile.env if profile else {})}
        for key in provider_api_env_keys('codex'):
            if key not in env and key in api and api[key]:
                env[key] = api[key]
        unsets = ['unset ' + key for key in self.launch['codex_native_unsets']]
        return '; '.join([*unsets, export_env_clause(env), invocation])


def _has_live_children(source, parent):
    # The app-server can retain an already-exited Git helper in /proc.
    for child in source.children(parent):
        try:
            if process(child, strict=True)[0] == parent:
                return True
        except ProcessLookupError:
            continue
    return False


def _rollout(sessions_root, name, sid):
    _require(isinstance(name, str), 'not_durable')
    candidate = Path(name).resolve(strict=True)
    _require(str(UUID(sid)) == sid and candidate == Path(name) and candidate.is_file()
             and candidate.is_relative_to(sessions_root) and candidate.name.endswith(sid + '.jsonl'),
             'session_conflict')
    return candidate


def checkpoint(sessions_root, cwd, sid, name):
    return _inspect_rollout(sessions_root, cwd, sid, name)[0]


def _inspect_rollout(sessions_root, cwd, sid, name):
    path = _rollout(sessions_root, name, sid)
    digest = hashlib.sha256()
    seen_session = False
    items = 0
    pending = set()
    settled = False
    with path.open('rb') as log:
        for line in log:
            _require(line.endswith(b'\n'), 'not_durable')
            item = json.loads(line)
            if item['type'] == 'session_meta':
                data = item['payload']
                _require(data['id'] == sid and Path(data['cwd']).resolve() == cwd, 'session_conflict')
                seen_session = True
            if item['type'] == 'event_msg':
                event = item['payload']
                kind = event.get('type')
                turn = event.get('turn_id')
                if turn and kind == 'task_started':
                    pending.add(turn)
                elif turn and kind in {'task_complete', 'turn_aborted'}:
                    pending.discard(turn)
                    settled = True
            if item['type'] in {'response_item', 'compacted'}:
                digest.update(line)
                items += 1
    _require(seen_session and items, 'not_durable')
    return dict(session_id=sid, session_path=str(path), leaf_id=sid, revision=digest.hexdigest()), bool(pending) or not settled


def _rpc(client, method, params):
    client.send_json({'id': method, 'method': method, 'params': params})
    reply = client.receive_response(method, deadline=monotonic() + 1.5)
    _require(reply is not None and 'result' in reply, 'editor_unavailable')
    return reply['result']
