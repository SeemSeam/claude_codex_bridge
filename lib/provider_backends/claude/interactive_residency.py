"""Exact native Claude transcript checkpoints for ordinary tmux panes."""
from __future__ import annotations

import json
from pathlib import Path
import shlex
import sys
from uuid import UUID

from provider_backends.claude import residency_hook
from provider_backends.residency.claude import _History
from provider_backends.residency.frontend_pane import FrontendPane
from provider_backends.residency.native_pane import _require
from terminal_runtime.retained_frame import read_record


SESSION_MARKER = '__CCB_EXACT_CLAUDE_SESSION__'


def hook_settings(settings):
    hooks = settings.setdefault('hooks', {})
    command = shlex.join([sys.executable, '-I', residency_hook.__file__])
    for event in residency_hook.EVENTS:
        hooks.setdefault(event, []).append({'hooks': [{'type': 'command', 'command': command}]})


def session_path(roots, path, session_id):
    _require(_session_id(session_id), 'session_conflict')
    candidate = Path(path).resolve(strict=True)
    _require(candidate == Path(path) and candidate.name == session_id + '.jsonl'
             and candidate.is_file() and candidate.is_relative_to(roots), 'session_conflict')
    return candidate


def exact_previous(previous, *, projects, cwd):
    sid = previous.get('claude_session_id')
    if not sid and previous.get('old_claude_session_id'):
        return None
    if sid and not _session_id(sid):
        return None
    matches = []
    for path in projects.glob(f'*/{sid or "*"}.jsonl'):
        if not _session_id(path.stem):
            continue
        try:
            candidate = session_path(projects, path, path.stem)
            with candidate.open('rb') as stream:
                for raw in stream:
                    event = json.loads(raw)
                    if event.get('sessionId') == path.stem and event.get('cwd'):
                        if Path(event['cwd']).resolve() == cwd and _History(str(candidate), path.stem).refresh().records:
                            matches.append(path.stem)
                        break
        except (OSError, ValueError, TypeError, RuntimeError):
            return None
        if len(matches) > 1:
            return None
    return matches[0] if matches else None


def _session_id(value):
    try:
        return str(UUID(value)) == value
    except (ValueError, TypeError, AttributeError):
        return False


class InteractiveClaude(FrontendPane):
    def __init__(self, runtime, launch, layout):
        super().__init__(runtime, launch, layout)
        self.projects = Path(launch['claude_projects_root'])
        _require(self.projects.resolve().is_relative_to(layout.agent_provider_state_dir(runtime.agent_name, 'claude')),
                 'session_conflict')

    def observe_session(self, terminal):
        path = self.runtime_dir / residency_hook.STATE_NAME
        try:
            stamp = path.stat().st_mtime_ns
            observation = read_record(path)
            _require(stamp == path.stat().st_mtime_ns, 'editor_unavailable')
        except FileNotFoundError:
            _require(False, 'editor_unavailable')
        _require(observation.get('generation') == terminal['generation'], 'editor_unavailable')
        _require(Path(observation['cwd']).resolve() == self.cwd, 'session_conflict')
        sid = observation['session_id']
        transcript = session_path(self.projects, observation['session_path'], sid)
        # Claude appends bookkeeping even after Stop. The lifecycle hook
        # supplies the activity boundary; the checkpoint seals the transcript.
        return (dict(session_id=sid, session_path=str(transcript), leaf_id=sid, branch_generation=sid),
                observation['event'] not in {'Stop', 'SessionStart'}, stamp)

    def checkpoint(self, probe):
        return checkpoint(self.projects, self.cwd, probe['session_id'], probe['session_path'])

    def _native_command(self, saved):
        from provider_backends.claude.launcher_runtime.service import (
            claude_respawn_credential_env, rehydrate_claude_persisted_start_cmd,
        )

        session = saved['session_id']
        template = self.launch.get('claude_restart_command') or ''
        _require(_session_id(session) and template.count(SESSION_MARKER) == 1, 'exact_resume_unavailable')
        return rehydrate_claude_persisted_start_cmd(
            template.replace(SESSION_MARKER, '--resume ' + shlex.quote(session)),
            credential_env=claude_respawn_credential_env(self.runtime_dir),
        )


def checkpoint(projects, cwd, sid, name):
    path = session_path(projects, name, sid)
    history = _History(str(path), sid).refresh()
    _require(history.records and not history.writing, 'not_durable')
    _require(exact_previous({'claude_session_id': sid}, projects=projects, cwd=cwd) == sid, 'session_conflict')
    return dict(session_id=sid, session_path=str(path), leaf_id=sid, revision=history.revision)
