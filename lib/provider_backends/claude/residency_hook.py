"""Record Claude's native session and lifecycle in its CCB runtime directory."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

if __package__ in {None, ''}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from storage.atomic import atomic_write_json

EVENTS = ('SessionStart', 'UserPromptSubmit', 'Stop', 'StopFailure', 'SessionEnd')
STATE_NAME = 'claude-native-residency.json'


def main():
    generation = os.environ.get('CCB_NATIVE_FRONTEND_GENERATION')
    runtime = os.environ.get('CCB_CALLER_RUNTIME_DIR')
    if not generation or not runtime:
        return
    raw = sys.stdin.buffer.read(2 * 1024 * 1024)
    payload = json.loads(raw)
    event = payload.get('hook_event_name')
    if event in EVENTS:
        atomic_write_json(Path(runtime) / STATE_NAME, {
            'generation': generation, 'event': event, 'cwd': payload['cwd'],
            'session_id': payload['session_id'], 'session_path': payload['transcript_path'],
        })


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError):
        pass
