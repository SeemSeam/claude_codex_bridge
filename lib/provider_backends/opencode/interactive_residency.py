"""Checkpoint and reopen an ordinary OpenCode terminal in CCB-owned storage."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shlex

from opencode_runtime.storage import OpenCodeStorageAccessor
from provider_backends.residency.local_editor import LocalEditorPane
from provider_backends.residency.native_pane import _require

SESSION_ID = re.compile(r'ses_[A-Za-z0-9]{8,128}')
_DB_SPEC = 'ccb opencode native history 1\n'



def terminal_supported(spec, launch):
    """Use the local TUI and CCB-owned state only when its launch is compatible."""
    from provider_backends.residency.opencode import validate
    from provider_core.runtime_shared import provider_start_parts

    parts = provider_start_parts('opencode')
    args = [*parts, *spec.startup_args]
    controlled = ('OPENCODE_TUI_CONFIG', 'OPENCODE_DB_PATH', 'OPENCODE_PURE')
    profile_env = getattr(getattr(spec, 'provider_profile', None), 'env', {}) or {}
    if (spec.provider_command_template or launch.get('opencode_api_url')
            or str(launch.get('opencode_api_version', 1)) != '1'
            or os.environ.get('CCB_OPENCODE_API_URL') or os.environ.get('CCB_OPENCODE_API_VERSION', '1') != '1'
            or any(key in spec.env or key in profile_env or os.environ.get(key) for key in controlled)
            or os.environ.get('OPENCODE_START_CMD') or '--pure' in args):
        return False
    try:
        validate(args)
    except ValueError:
        return False
    return True


def _storage(data_home):
    directory = data_home / 'opencode'
    path = directory / 'opencode.db'
    _require(path.is_file() and path.resolve(strict=True) == path, 'history_unavailable')
    return OpenCodeStorageAccessor(directory / 'storage', db_env_var=''), path


def exact_session(data_home, work_dir, session_id=None, *, allow_empty=False):
    """Select an existing bound session or the sole local session."""
    storage, _ = _storage(data_home)
    if session_id:
        _require(isinstance(session_id, str) and SESSION_ID.fullmatch(session_id), 'session_conflict')
        rows = storage.fetch_opencode_db_rows('SELECT id, directory FROM session WHERE id = ?', (session_id,))
    else:
        rows = storage.fetch_opencode_db_rows(
            'SELECT id, directory FROM session WHERE directory = ? LIMIT 2',
            (str(work_dir),),
        )
    if not rows and not session_id and allow_empty:
        return None
    _require(len(rows) == 1 and SESSION_ID.fullmatch(rows[0]['id'])
             and Path(rows[0]['directory']).resolve() == work_dir, 'exact_resume_unavailable')
    return rows[0]['id']


class InteractiveOpenCode(LocalEditorPane):
    def __init__(self, runtime, launch, layout):
        super().__init__(runtime, launch, layout, session_directory=False)
        self.data_home = layout.agent_provider_state_dir(runtime.agent_name, 'opencode') / 'data'
        _require(runtime.provider == 'opencode' and launch.get('opencode_native_residency') is True
                 and launch.get('opencode_data_home') == str(self.data_home)
                 and not launch.get('ccb_worker_signature'), 'session_conflict')
        self.bind_editor('opencode_residency_socket')

    def native(self, operation):
        result, ancestry, input_state = self._observe_editor(operation)
        sid = result.get('sessionId')
        _require(type(result.get('activity')) is int and result['activity'] >= 0, 'native_unknown')
        _require((isinstance(sid, str) and SESSION_ID.fullmatch(sid))
                 or (sid is None and result.get('freshHome') is True), result.get('reason') or 'native_unknown')
        return dict(state=result['state'], reason=result.get('reason'), pid=result['pid'],
                    runtime_instance_id=result['instance'], session_id=sid,
                    session_path=str(self.data_home / 'opencode' / 'opencode.db'), leaf_id=sid,
                    branch_generation=sid, activity_epoch=result['activity'], ingress_ready=result['state'] == 'idle',
                    **input_state), ancestry

    def exit(self, ancestry, *, commit, session_id, session_path, leaf_id, branch_generation, activity_epoch,
             runtime_instance_id, terminal_input_epoch=None):
        native = dict(sessionId=session_id, instance=runtime_instance_id, activity=activity_epoch)
        return self._exit_editor(ancestry, commit=commit, terminal_input_epoch=terminal_input_epoch, native=native)

    @staticmethod
    def _editor_identity(probe):
        return dict(instance=probe['runtime_instance_id'], sessionId=probe['session_id'])

    def submit(self, prompt, *, probe, ancestry):
        result, _ = self._request('interactive_submit', expected=ancestry, prompt=prompt,
                                  sessionId=probe['session_id'], instance=probe['runtime_instance_id'],
                                  activity=probe['activity_epoch'])
        _require(result['instance'] == probe['runtime_instance_id'], 'unexpected_instance')
        _require(result['state'] in {'submitted', 'blocked'}, 'submission_unconfirmed')
        return result['state'] == 'submitted'

    def checkpoint(self, probe):
        _require(probe.get('session_id'), 'not_durable')
        return checkpoint(self.data_home, self.cwd, probe.get('session_id'), database=probe.get('session_path'))

    def _native_command(self, saved):
        sid = saved.get('session_id')
        template = self.launch.get('opencode_restart_command') or ''
        _require(isinstance(sid, str) and SESSION_ID.fullmatch(sid) and template, 'exact_resume_unavailable')
        return f'{template} --session {shlex.quote(sid)}'


def checkpoint(data_home, work_dir, sid, *, database=None):
    """Read one persisted history revision from an isolated snapshot of the managed DB."""
    storage, path = _storage(data_home)
    _require(isinstance(sid, str) and SESSION_ID.fullmatch(sid)
             and (database is None or database == str(path)), 'session_conflict')
    digest = hashlib.sha256(_DB_SPEC.encode())
    with storage.observation():
        rows = storage.fetch_opencode_db_rows(
            'SELECT id, project_id, directory, parent_id FROM session WHERE id = ?', (sid,))
        _require(len(rows) == 1 and Path(rows[0]['directory']).resolve() == work_dir, 'session_conflict')
        messages = storage.fetch_opencode_db_rows(
            'SELECT id, data FROM message WHERE session_id = ? ORDER BY time_created, id', (sid,))
        parts = storage.fetch_opencode_db_rows(
            'SELECT id, message_id, data FROM part WHERE session_id = ? ORDER BY time_created, id', (sid,))
        _require(messages and parts, 'not_durable')
        for group in (rows, messages, parts):
            digest.update(json.dumps([tuple(row) for row in group], separators=(',', ':')).encode() + b'\n')
    return dict(session_id=sid, session_path=str(path), leaf_id=messages[-1]['id'], revision=digest.hexdigest())
