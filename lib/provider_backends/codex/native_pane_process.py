"""Co-locate Codex's native TUI and app-server under the ordinary pane relay."""
from __future__ import annotations

import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys

if __package__ in {None, ''}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from provider_backends.codex.bridge_runtime.app_server import ManagedCodexAppServer
from provider_backends.codex.runtime_artifacts import codex_runtime_artifact_layout
from storage.atomic import atomic_write_json, atomic_write_text

OWNER_NAME = 'codex-native-frontend.json'


def with_profile_api(runtime, command):
    return 'exec ' + shlex.join([sys.executable, '-I', __file__, '--with-profile-api', str(runtime), command])


def main():
    if sys.argv[1] == '--with-profile-api':
        from provider_profiles import load_resolved_provider_profile

        profile = load_resolved_provider_profile(Path(sys.argv[2]))
        if profile is not None:
            key = profile.env.get('OPENAI_API_KEY')
            if key:
                os.environ['OPENAI_API_KEY'] = key
            elif not profile.inherit_api:
                os.environ.pop('OPENAI_API_KEY', None)
        os.execl('/bin/sh', 'sh', '-c', sys.argv[3])
    runtime = Path(sys.argv[1])
    artifacts = codex_runtime_artifact_layout(runtime)
    directory = artifacts.app_server_socket.parent
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid():
            return 1
        if info.st_mode & 0o022:
            os.fchmod(fd, info.st_mode & 0o755)
    finally:
        os.close(fd)
    manager = ManagedCodexAppServer(runtime)
    if not manager.start():
        return 1
    tui = None

    def interrupt(signum, _frame):
        if tui is not None and tui.poll() is None:
            tui.send_signal(signum)

    for signum in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, interrupt)
    try:
        atomic_write_text(artifacts.app_server_remote_marker, str(artifacts.app_server_socket) + '\n')
        tui = subprocess.Popen(sys.argv[2:])
        atomic_write_json(runtime / OWNER_NAME, {
            'generation': os.environ['CCB_NATIVE_FRONTEND_GENERATION'], 'tui': tui.pid,
            'owner': os.getpid(),
        })
        return tui.wait()
    finally:
        if tui is not None and tui.poll() is None:
            tui.terminate()
            try:
                tui.wait(timeout=2)
            except subprocess.TimeoutExpired:
                tui.kill()
                tui.wait(timeout=2)
        manager.stop()


if __name__ == '__main__':
    sys.exit(main())
