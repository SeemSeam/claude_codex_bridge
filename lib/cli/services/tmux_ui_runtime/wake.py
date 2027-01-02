"""Wake a sleeping native pane through the daemon that owns its tmux server."""
from __future__ import annotations

import os
from pathlib import Path
import re
import shlex
import subprocess
import sys


def tmux_command(tmux_socket: str, daemon_socket: str) -> str:
    argv = [sys.executable, '-I', str(Path(__file__).resolve()), tmux_socket, daemon_socket]
    return shlex.join(argv).replace('#', '##') + ' #{q:pane_id}'


def wake_pane(tmux_socket: str, daemon_socket: str, pane_id: str) -> bool:
    from ccbd.socket_client import CcbdClient, CcbdClientError

    if not re.fullmatch(r'%[0-9]+', pane_id):
        return False
    try:
        pane = subprocess.check_output(
            ['tmux', '-S', tmux_socket, 'display-message', '-p', '-t', pane_id,
             '#{pane_id}|#{@ccb_managed_by}|#{@ccb_project_id}|#{@ccb_agent}'],
            timeout=2, text=True, stderr=subprocess.DEVNULL,
        )
        actual, owner, project, agent = pane.rstrip('\n').split('|')
        if (actual, owner) != (pane_id, 'ccbd') or not project or not agent:
            return False
        client = CcbdClient(daemon_socket, timeout_s=2)
        identified = client.ping('ccbd')
        if (identified.get('project_id') != project
                or os.path.realpath(identified.get('tmux_socket_path') or '') != os.path.realpath(tmux_socket)):
            return False
        rows = client.request('project_residency', {'action': 'status'}).get('agents', ())
        if not any(row.get('name') == agent and (
            row.get('state') in {'cold', 'hibernated', 'blocked'}
            or (row.get('state') == 'wake_failed' and row.get('action') == 'wake')
        ) for row in rows):
            return False
        result = client.request('project_residency', {'action': 'wake', 'agent': agent})
        return result.get('status') == 'accepted'
    except (CcbdClientError, OSError, ValueError, subprocess.SubprocessError):
        return False


if __name__ == '__main__':
    # tmux starts this file with isolated Python and no project import paths.
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    if len(sys.argv) == 4:
        wake_pane(*sys.argv[1:])
