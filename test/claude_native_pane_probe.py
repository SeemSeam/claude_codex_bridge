"""Probe Claude Code's native composer, exit shortcut and exact resume in private tmux."""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from time import monotonic, sleep
from uuid import uuid4

from omp_worker_fixture import isolated_run
from provider_backends.residency.claude import _History
from provider_execution.draft_observation import inspect_screen
from terminal_runtime.tmux_backend import TmuxBackend
from residency_loopback import Loopback
import residency_models


class ClaudeNativeProbe:
    """Run the native UI against the sandbox model with a known session UUID."""

    def __init__(self, root, _loop):
        self.root = root
        self.project = root / 'project'
        self.config = root / '.claude'
        self.session_id = str(uuid4())
        socket = root / 'tmux.sock'
        self.tmux_base = ['tmux', '-f', '/dev/null', '-S', str(socket)]
        self.backend = TmuxBackend(socket_path=str(socket))

    def run(self):
        self.project.mkdir()
        self.config.mkdir()
        # Seed only local onboarding and trust for this fixture's own workspace.
        (self.config / '.claude.json').write_text(json.dumps({
            'hasCompletedOnboarding': True,
            'projects': {str(self.project): {'hasTrustDialogAccepted': True}},
            'customApiKeyResponses': {'approved': ['local']},
        }))
        loop = Loopback()
        loop.install(residency_models)
        model = residency_models.config('claude', 'beta', loop.url('beta'))
        loop.declare('beta', model['protocol'])
        self.env = dict(os.environ, **model['env'], CLAUDE_CONFIG_DIR=str(self.config), IS_SANDBOX='1')
        self.setup_editor()
        self.args = ['claude', '--tools', '', '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}',
                     '--setting-sources', '', '--model', 'claude-sonnet-4-6']
        first, draft, second = ('ccb-native-claude-baseline', 'ccb-unsent-claude-draft',
                                'ccb-resumed-claude-followup')
        loop.expect('beta', first, draft, second)
        try:
            self.open_pane()
            self.submit(first)
            self.wait(lambda: 'local confirmation' in self.screen(), 'first Claude response did not render')
            path = self.wait(lambda: next(self.config.glob(f'projects/*/{self.session_id}.jsonl'), None),
                             'Claude did not persist the selected session')
            self.wait(self.empty, 'Claude editor did not return to idle')
            history = _History(str(path), self.session_id)
            self.wait(lambda: history.refresh().records and all(
                marker in path.read_text() for marker in (first, 'local confirmation')
            ), 'Claude did not persist the completed native turn')
            revision = history.revision
            self.quit_probe(draft)
            assert all(draft not in call.seen for call in loop.history('beta'))
            self.open_pane(resume=True)
            self.wait(lambda: first in self.screen() and self.empty(), 'Claude did not reopen its original pane')
            assert history.refresh().revision == revision
            self.submit(second)
            continued = self.wait(lambda: next((call for call in loop.history('beta', 'task')
                                                if second in call.markers), None),
                                  'Claude did not submit the new turn')
            assert first in continued.seen
            self.wait(lambda: 'local confirmation' in self.screen() and second in path.read_text() and self.empty(),
                      'Claude did not append the new turn to the original transcript')
            print('Claude native restart preserved the same transcript, prior conversation and new prompt', flush=True)
        finally:
            subprocess.run([*self.tmux_base, 'kill-server'], cwd=self.project, env=self.env,
                           capture_output=True, timeout=5)
            loop.shutdown()
            loop.server_close()

    def setup_editor(self):
        pass

    def open_pane(self, *, resume=False):
        args = [*self.args, '--resume' if resume else '--session-id', self.session_id]
        if resume:
            self.tmux('respawn-pane', '-t', self.pane, shlex.join(args))
        else:
            self.pane = self.tmux('new-session', '-d', '-P', '-F', '#{pane_id}', '-s', 'fixture',
                                  '-x', '110', '-y', '32', shlex.join(args)).strip()
            self.tmux('set-option', '-p', '-t', self.pane, 'remain-on-exit', 'on')
        self.wait(self.empty, 'Claude did not present the native composer')

    def quit_probe(self, draft):
        self.type(draft)
        self.key('Home')
        self.wait(lambda: self.composer()['cursor_x'] <= 2, 'Home did not move to the draft start')
        self.key('C-d')
        sleep(.5)
        assert not self.dead()
        print('Claude Ctrl+D refuses exit with draft; draft intact:', draft in self.screen(), flush=True)
        self.key('End', 'C-u')
        self.wait(self.empty, 'Claude did not clear the test draft')
        self.key('C-d')
        sleep(.5)
        if not self.dead():
            print('Claude advertised a second quit key:', 'again' in self.screen().lower(), flush=True)
            self.key('C-d')
        self.wait(self.dead, 'Claude did not exit from empty composer')
        assert self.tmux('display-message', '-p', '-t', self.pane, '#{pane_dead_status}').strip() == '0'

    def composer(self):
        return self.backend.capture_composer(self.pane)

    def empty(self):
        return inspect_screen('claude', self.composer(), binding='fixture').state == 'empty'

    def submit(self, prompt):
        self.type(prompt)
        self.key('Enter')

    def type(self, prompt):
        self.tmux('send-keys', '-l', '-t', self.pane, prompt)
        self.wait(lambda: prompt in self.screen(), 'Claude did not render native input')

    def key(self, *keys):
        self.tmux('send-keys', '-t', self.pane, *keys)

    def dead(self):
        return self.tmux('display-message', '-p', '-t', self.pane, '#{pane_dead}').strip() == '1'

    def screen(self):
        return self.tmux('capture-pane', '-p', '-t', self.pane)

    def tmux(self, *args):
        return subprocess.check_output([*self.tmux_base, *args], cwd=self.project, env=self.env, text=True, timeout=4)

    def wait(self, condition, label):
        deadline = monotonic() + 20
        while monotonic() < deadline:
            if value := condition():
                return value
            sleep(.05)
        raise AssertionError(f'{label}\n{self.screen()[-1800:]}')


class ExternalEditorProbe(ClaudeNativeProbe):
    def setup_editor(self):
        script = self.root / 'editor.py'
        self.sample = self.root / 'draft-sample.json'
        self.install = self.root / 'draft-install.txt'
        script.write_text(
            'import json, sys\n'
            'from pathlib import Path\n'
            'sample, install, path = map(Path, sys.argv[1:])\n'
            'text = path.read_text()\n'
            'sample.write_text(json.dumps({"text": text}))\n'
            'if install.exists(): path.write_text(install.read_text())\n'
        )
        self.env['VISUAL'] = self.env['EDITOR'] = shlex.join(
            [sys.executable, str(script), str(self.sample), str(self.install)]
        )

    def consult_editor(self):
        self.sample.unlink(missing_ok=True)
        self.key('C-g')
        self.wait(self.sample.exists, 'Claude did not call the external editor')
        return self.wait(lambda: json.loads(self.sample.read_bytes()), 'Claude external editor returned no sample')['text']

    def quit_probe(self, draft):
        assert not self.consult_editor()
        self.wait(self.empty, 'Claude composer did not recover after reading empty draft')
        self.type(draft)
        assert self.consult_editor() == draft
        self.wait(lambda: draft in self.screen(), 'Claude lost the observed native draft')
        self.key('End', 'C-u')
        self.wait(self.empty, 'Claude draft did not clear')
        self.install.write_text(draft)
        assert not self.consult_editor()
        self.wait(lambda: draft in self.screen(), 'Claude did not install returned unsent text')
        self.install.unlink()
        self.key('End', 'C-u')
        self.wait(self.empty, 'Claude did not clear the installed test draft')
        self.key('C-d')
        sleep(.5)
        if not self.dead():
            self.key('C-d')
        self.wait(self.dead, 'Claude did not exit from its proved empty composer')
        print('Claude external editor reads the current draft and installs unsent text', flush=True)


if __name__ == '__main__':
    arguments = sys.argv[1:]
    probe = ExternalEditorProbe if '--external-editor' in arguments else ClaudeNativeProbe
    isolated_run(probe, [arg for arg in arguments if arg != '--external-editor'])
