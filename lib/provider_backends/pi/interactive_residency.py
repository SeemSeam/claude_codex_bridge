"""Exact reuse of an ordinary Pi terminal after a cooperative native exit."""
from __future__ import annotations

import json
from pathlib import Path
import shlex

from provider_backends.pi.session import render_restart_command, validate_native_session_binding
from provider_backends.residency.local_editor import LocalEditorPane, control_socket as local_control_socket
from provider_backends.residency.native_pane import _require
from provider_backends.residency.pi import _history_bytes, _read_history


def control_socket(runtime_dir: Path, launch_id: str) -> Path:
    return local_control_socket(runtime_dir, launch_id, 'pi')


class InteractivePi(LocalEditorPane):
    def __init__(self, runtime, launch, layout):
        super().__init__(runtime, launch, layout)
        _require(runtime.provider == 'pi' and launch.get('pi_restore_enabled') is True
                 and not launch.get('pi_explicit_session_control') and not launch.get('ccb_worker_signature'),
                 'session_conflict')
        self.bind_editor('pi_residency_socket')

    def native(self, operation):
        result, ancestry, input_state = self._observe_editor(operation)
        _require(isinstance(result.get('activity'), int) and result.get('sessionId'), 'native_unknown')
        probe = dict(state=result['state'], reason=result.get('reason'), pid=result['pid'],
                     runtime_instance_id=result['instance'], session_id=result['sessionId'],
                     session_path=result.get('sessionFile'), leaf_id=result.get('leafId'),
                     branch_generation=result.get('leafId'), activity_epoch=result['activity'],
                     ingress_ready=result['state'] == 'idle')
        return {**probe, **input_state}, ancestry

    def exit(self, ancestry, *, commit, session_id, session_path, leaf_id, branch_generation, activity_epoch,
             runtime_instance_id, terminal_input_epoch=None):
        native = dict(sessionId=session_id, sessionFile=session_path, leafId=leaf_id,
                      activity=activity_epoch, instance=runtime_instance_id)
        return self._exit_editor(ancestry, commit=commit, terminal_input_epoch=terminal_input_epoch, native=native)

    @staticmethod
    def _editor_identity(probe):
        return dict(instance=probe['runtime_instance_id'], sessionId=probe['session_id'],
                    sessionFile=probe['session_path'], leafId=probe['leaf_id'])

    def submit(self, prompt, *, session_id, commit):
        probe, ancestry = self.native('interactive_probe')
        if probe['state'] != 'idle' or probe['session_id'] != session_id:
            return False
        result, _ = self._request(
            'interactive_submit', expected=ancestry, commit=commit, prompt=prompt,
            instance=probe['runtime_instance_id'], sessionId=session_id, sessionFile=probe['session_path'],
            leafId=probe['leaf_id'], activity=probe['activity_epoch'],
        )
        _require(result['instance'] == probe['runtime_instance_id'], 'unexpected_instance')
        return result['state'] != 'blocked'

    def checkpoint(self, probe):
        return checkpoint(probe, work_dir=self.cwd, session_dir=self.sessions)

    def matches_wake_checkpoint(self, before, probe):
        if 'empty_journal_bytes' not in before:
            return super().matches_wake_checkpoint(before, probe)
        after = self.checkpoint(probe)
        if any(after.get(key) != before[key] for key in ('session_id', 'session_path')):
            return False
        raw = _read_history(after['session_path'])
        size = before['empty_journal_bytes']
        if type(size) is not int or not 0 < size <= len(raw) or after.get('empty_journal_bytes') != len(raw):
            return False
        revision, leaf = _history_bytes(raw[:size], before['session_id'])
        if revision != before['revision'] or leaf != before['leaf_id']:
            return False
        # Pi repeats its initial model and thinking entries on startup when the
        # original journal has no messages. Verify the whole original prefix
        # and allow only those two native metadata types after it.
        return all(json.loads(line)['type'] in {'model_change', 'thinking_level_change'}
                   for line in raw[size:].splitlines())

    def _native_command(self, saved):
        command = render_restart_command(
            self.launch.get('pi_restart_start_cmd_template') or '',
            exact_args='--session ' + shlex.quote(saved['session_path']), native_residency=True,
        )
        _require(command, 'exact_resume_unavailable')
        return command


def checkpoint(probe, *, work_dir, session_dir):
    session_id, path, leaf = (probe.get(key) for key in ('session_id', 'session_path', 'leaf_id'))
    _require(all(isinstance(value, str) and value for value in (session_id, path, leaf)), 'not_durable')
    valid, reason = validate_native_session_binding(
        session_id=session_id, session_path=Path(path), work_dir=work_dir, session_dir=session_dir,
    )
    _require(valid, reason)
    raw = _read_history(path)
    revision, persisted_leaf = _history_bytes(raw, session_id)
    _require(persisted_leaf == leaf, 'history_leaf_changed')
    result = dict(session_id=session_id, session_path=path, leaf_id=leaf, revision=revision)
    if all(json.loads(line)['type'] in {'session', 'model_change', 'thinking_level_change', 'session_info'}
           for line in raw.splitlines()):
        result['empty_journal_bytes'] = len(raw)
    return result
