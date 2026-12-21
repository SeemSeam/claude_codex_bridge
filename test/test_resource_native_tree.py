from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys

import pytest

from project.identity_store import ensure_project_identity
from resource_usage.discovery import resolve_project
from resource_usage.memory import scan_memory
from storage.paths import PathLayout


@pytest.mark.skipif(sys.platform not in ('darwin', 'linux'), reason='native process sampling')
def test_live_tree_does_not_include_unrelated_same_executable(tmp_path: Path):
    project = tmp_path.resolve() / 'fixture'
    (project / '.ccb').mkdir(parents=True)
    identity = ensure_project_identity(project)
    runtime = PathLayout(project).agent_runtime_path('lab')
    runtime.parent.mkdir(parents=True, exist_ok=True)
    # The sampler and the two managed processes all have the same executable.
    # Only the two behind the runtime record belong to this project.
    program = '''
import subprocess, sys
with subprocess.Popen([sys.executable, '-I', '-B', '-c', 'import sys; print("ready", flush=True); sys.stdin.read()'], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
    print(child.stdout.readline().decode().strip(), flush=True)
    sys.stdin.read()
    child.stdin.close()
'''
    with subprocess.Popen([sys.executable, '-I', '-B', '-c', program], cwd=project,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
        try:
            assert process.stdout.readline().strip() == b'ready'
            runtime.write_text(json.dumps({
                'record_type': 'agent_runtime', 'schema_version': 1, 'agent_name': 'lab',
                'project_id': identity.project_id, 'provider': 'codex', 'state': 'idle',
                'runtime_pid': process.pid, 'pid': process.pid, 'managed_by': 'ccbd',
                'started_at': datetime.now(timezone.utc).isoformat(),
            }), encoding='utf-8')
            report = scan_memory(resolve_project(project))
        finally:
            process.stdin.close()
    assert report['process_count'] == 2, report
    row = report['by_agent']['lab']
    assert row['process_count'] == 2
    assert row['rss_bytes'] == report['rss_bytes'] > 0
    if sys.platform == 'darwin':
        assert row['footprint_bytes'] > 0 and row['pss_bytes'] is None
    else:
        assert row['pss_bytes'] > 0 and row['footprint_bytes'] is None
