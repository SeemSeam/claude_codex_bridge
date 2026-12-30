"""Compare a real Codex TUI's draft with its app-server thread observation."""
from __future__ import annotations

from contextlib import contextmanager
import os
import json
import re
import sys
from pathlib import Path
import shlex
import subprocess
from time import monotonic, sleep

from omp_worker_fixture import isolated_run
from provider_backends.codex.app_server_followup import _UnixWebSocket, app_server_socket_ready
from provider_backends.residency.codex import _revision
from provider_execution.draft_observation import inspect_screen
from terminal_runtime.tmux_backend import TmuxBackend
from residency_loopback import Loopback
import residency_models


class CodexNativeProbe:
    """Prove which native state can authorize Codex pane hibernation."""

    quit_chord = ('C-d',)
    keymap = ''
    disable_paste_burst = False

    def __init__(self, root, _loop):
        self.root = root
        self.project = root / 'project'
        self.home = root / 'codex'
        self.socket = root / 'codex.sock'
        self.base = ['tmux', '-f', '/dev/null', '-S', str(root / 'tmux.sock')]

    def run(self):
        self.project.mkdir()
        self.home.mkdir()
        loop = Loopback()
        loop.install(residency_models)
        loop.declare('beta', residency_models.PROTOCOLS['codex'])
        config = residency_models.codex_config(loop.url('beta') + '/v1')
        if self.disable_paste_burst:
            config = 'disable_paste_burst = true\n' + config
        config += ('env_key = "OPENAI_API_KEY"\nrequires_openai_auth = false\nsupports_websockets = false\n'
                   f'[projects."{self.project}"]\ntrust_level = "trusted"\n')
        (self.home / 'config.toml').write_text(config + self.keymap)
        sample = self.root / 'editor-probe.json'
        editor = self.root / 'check-editor.py'
        editor.write_text(
            'import json, os, sys\n'
            'path = sys.argv[-1]\n'
            'with open(sys.argv[1], "w") as out:\n'
            '    json.dump({"empty": os.stat(path).st_size == 0}, out)\n'
        )
        self.env = dict(os.environ, CODEX_HOME=str(self.home), OPENAI_API_KEY='synthetic-loopback-key',
                        VISUAL=shlex.join([sys.executable, str(editor), str(sample)]))
        self.editor_sample = sample
        try:
            with self.app_server():
                self.open_pane()
                token = 'ccb-native-codex-baseline'
                loop.expect('beta', token, 'ccb-unsent-codex-draft')
                self.type(token)
                # The renderer can show text before Codex's paste-burst window has closed.
                sleep(.3)
                self.tmux('send-keys', '-t', self.pane, 'C-m')
                self.wait(lambda: loop.history('beta', 'task'), 'native turn did not reach the loopback model')
                self.wait(lambda: 'local confirmation' in self.screen(), 'native answer not visible')
                with _UnixWebSocket(self.socket, timeout_s=4) as client:
                    self.initialize(client)
                    threads = self.rpc(client, 'thread/list', {})['data']
                    thread, = (item['id'] for item in threads if item.get('cwd') == str(self.project))
                    history = self.assert_draft(client, thread)
                    self.probe_input(loop)
            if self.exited():
                self.assert_exact_reopen(thread, history, loop, token)
        finally:
            subprocess.run([*self.base, 'kill-server'], cwd=self.project, env=self.env, capture_output=True, timeout=4)
            loop.shutdown()
            loop.server_close()

    @contextmanager
    def app_server(self):
        with (self.root / 'app-server.log').open('a') as log:
            server = subprocess.Popen(['codex', 'app-server', '--listen', f'unix://{self.socket}'],
                                      cwd=self.project, env=self.env, stdout=log, stderr=log)
        try:
            self.wait(lambda: app_server_socket_ready(self.socket), 'Codex app-server not ready')
            yield server
        finally:
            server.terminate()
            server.wait(5)
            assert not app_server_socket_ready(self.socket)

    def open_pane(self, session_id=None):
        args = ['codex', '--remote', f'unix://{self.socket}', '-C', str(self.project)]
        if session_id is not None:
            cmd = shlex.join([*args, 'resume', session_id])
            self.tmux('respawn-pane', '-t', self.pane, cmd)
        else:
            self.pane = self.tmux('new-session', '-d', '-P', '-F', '#{pane_id}', '-s', 'fixture',
                                  '-x', '110', '-y', '32', shlex.join(args)).strip()
            self.tmux('set-option', '-p', '-t', self.pane, 'remain-on-exit', 'on')
            self.backend = TmuxBackend(socket_path=str(self.root / 'tmux.sock'))
        self.wait(lambda: 'fixture-model' in self.screen(), 'native Codex model not ready')

    def initialize(self, client):
        self.rpc(client, 'initialize', {'clientInfo': {'name': 'ccb-fixture', 'title': 'CCB Fixture', 'version': '1'}})
        client.send_json({'method': 'initialized', 'params': {}})

    def assert_exact_reopen(self, thread_id, history, loop, marker):
        with self.app_server():
            self.open_pane(thread_id)
            self.wait(lambda: marker in self.screen(), 'Codex did not replay prior text in its original pane')
            params = {'threadId': thread_id, 'includeTurns': True}
            with _UnixWebSocket(self.socket, timeout_s=4) as client:
                self.initialize(client)
                reopened = self.wait(lambda: self.idle_thread(client, params), 'resumed Codex native thread not idle')
                assert reopened['id'] == history['id'] and reopened['cwd'] == history['cwd']
                assert _revision(reopened) == _revision(history)
                followup = 'ccb-resumed-codex-ask'
                loop.expect('beta', followup)
                self.wait(self.empty_composer, 'reopened Codex editor was not ready')
                self.rpc(client, 'turn/start', {'threadId': thread_id, 'input': [
                    {'type': 'text', 'text': followup, 'text_elements': []},
                ]})
                native = self.wait(lambda: next((
                    call for call in loop.history('beta', 'task') if followup in call.markers
                ), None), 'native app-server ask did not reach the resumed thread')
                assert marker in native.seen
                self.wait(lambda: len(self.rpc(client, 'thread/read', params)['thread']['turns'])
                          > len(history['turns']), 'native resume turn was not attached to the original thread')
                self.after_exact_reopen(client, params, loop)
        print('Codex native restart preserved thread, workspace, history, and structured prompt routing', flush=True)

    def after_exact_reopen(self, client, params, loop):
        pass

    def assert_draft(self, client, thread):
        params = {'threadId': thread, 'includeTurns': True}
        before = self.wait(lambda: self.idle_thread(client, params), 'Codex thread did not settle')
        self.type('ccb-unsent-codex-draft')
        after = self.rpc(client, 'thread/read', params)['thread']
        assert before['status'] == after['status'] and before['turns'] == after['turns']
        print('native Codex draft visible while thread/read reported unchanged idle turns', flush=True)
        return before

    def probe_input(self, loop):
        self.tmux('send-keys', '-t', self.pane, 'Home')
        initial = self.wait(self.composer, 'native composer unavailable')
        self.tmux('send-keys', '-t', self.pane, 'C-g')
        self.wait(self.editor_sample.exists, 'external editor hook did not run')
        assert json.loads(self.editor_sample.read_bytes())['empty'] is False
        self.wait(lambda: 'ccb-unsent-codex-draft' in self.screen(), 'native draft missing after the editor returned')
        after = self.composer()
        print('Codex external editor observes draft; preserves cursor:',
              (initial['cursor_x'], initial['cursor_y']) == (after['cursor_x'], after['cursor_y']), flush=True)

        self.tmux('send-keys', '-t', self.pane, 'Home')
        self.wait(lambda: self.composer()['cursor_x'] == 2, 'Home did not move to the draft start')
        self.send_quit_chord()
        sleep(.5)
        live = self.tmux('display-message', '-p', '-t', self.pane, '#{pane_dead}').strip() == '0'
        intact = 'ccb-unsent-codex-draft' in self.screen()
        print('Codex quit chord refuses exit:', live, 'preserves full draft:', intact, flush=True)
        assert live
        if self.keymap:
            assert intact and self.composer()['cursor_x'] == 2
        assert all('ccb-unsent-codex-draft' not in call.seen for call in loop.history('beta'))

        self.tmux('send-keys', '-t', self.pane, 'End', 'C-u')
        empty = self.wait(lambda: self.empty_composer(), 'native composer did not become empty')
        lines = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', empty['text']).splitlines()
        # Enter the same visible string as draft content and return to column 2.
        placeholder = lines[empty['cursor_y']][2:].strip()
        self.type(placeholder)
        self.tmux('send-keys', '-t', self.pane, 'Home')
        self.wait(lambda: self.composer()['cursor_x'] == 2, 'look-alike draft cursor did not return home')
        lookalike = inspect_screen('codex', self.composer(), binding='fixture')
        print('Codex renderer classification of a look-alike draft:', lookalike.state, flush=True)

        self.tmux('send-keys', '-t', self.pane, 'End', 'C-u')
        self.wait(self.empty_composer, 'native composer did not clear again')
        self.before_empty_quit()
        self.send_quit_chord()
        sleep(.4)
        if not self.exited():
            print('Codex displayed a native quit confirmation:',
                  'again to quit' in self.screen().lower(), flush=True)
            if not self.keymap:
                self.send_quit_chord()
        sleep(.5)
        if self.quit_chord == ('C-d',):
            assert self.wait(self.exited, 'Codex did not exit from its empty native composer')
        print('Codex quit chord exited with an empty editor:', self.exited(), flush=True)

    def before_empty_quit(self):
        pass

    def send_quit_chord(self):
        self.tmux('send-keys', '-t', self.pane, *self.quit_chord)

    def exited(self):
        return self.tmux('display-message', '-p', '-t', self.pane, '#{pane_dead_status}').strip() == '0'

    def composer(self):
        return self.backend.capture_composer(self.pane)

    def empty_composer(self):
        screen = self.composer()
        return screen if inspect_screen('codex', screen, binding='fixture').state == 'empty' else None

    def idle_thread(self, client, params):
        thread = self.rpc(client, 'thread/read', params)['thread']
        return thread if thread['status']['type'] == 'idle' else None

    def type(self, text):
        self.tmux('send-keys', '-l', '-t', self.pane, text)
        self.wait(lambda: text in self.screen(), 'native Codex composer did not display the supplied text')

    def screen(self):
        return self.tmux('capture-pane', '-p', '-t', self.pane)

    def tmux(self, *args):
        return subprocess.check_output([*self.base, *args], cwd=self.project, env=self.env, text=True, timeout=4)

    def wait(self, condition, label):
        deadline = monotonic() + 20
        while monotonic() < deadline:
            if value := condition():
                return value
            sleep(.05)
        detail = self.screen()[-1800:] if hasattr(self, 'pane') else ''
        raise AssertionError(f'{label}\n{detail}')

    @staticmethod
    def rpc(client, method, params):
        client.send_json({'id': method, 'method': method, 'params': params})
        reply = client.receive_response(method, deadline=monotonic() + 4)
        assert reply and 'error' not in reply, (method, reply)
        return reply['result']


class RemappedEditorProbe(CodexNativeProbe):
    keymap = '\n[tui.keymap.editor]\ndelete_forward = ["delete"]\n'

    def before_empty_quit(self):
        text = 'ccb-codex-pending-paste'
        self.tmux('send-keys', '-l', '-t', self.pane, text,
                  ';', 'send-keys', '-t', self.pane, 'C-d')
        deadline = monotonic() + 1.5
        while monotonic() < deadline and not self.exited():
            sleep(.03)
        survives = not self.exited()
        intact = survives and text in self.screen()
        print('Codex same-batch paste and quit: editor survived:', survives, 'draft intact:', intact, flush=True)
        if self.disable_paste_burst:
            assert intact, 'the composer did not retain the paste with burst detection disabled'
        if intact:
            self.tmux('send-keys', '-t', self.pane, 'C-u')
            self.wait(self.empty_composer, 'native composer did not clear after the typeahead test')
        else:
            self.wait(self.exited, 'Codex neither retained the full paste nor exited')

    def send_quit_chord(self):
        if not self.exited():
            super().send_quit_chord()


class NoPasteBurstProbe(RemappedEditorProbe):
    disable_paste_burst = True


class BusyQuitProbe(NoPasteBurstProbe):
    def after_exact_reopen(self, client, params, loop):
        self.wait(lambda: self.idle_thread(client, params), 'previous structured turn is still active')
        self.wait(self.empty_composer, 'native composer is still busy')
        prompt = 'ccb-codex-native-active-turn'
        loop.expect('beta', prompt)
        loop.release.clear()
        try:
            self.type(prompt)
            self.tmux('send-keys', '-t', self.pane, 'C-m')
            self.wait(lambda: any(prompt in call.markers for call in loop.history('beta', 'task')),
                      'native turn did not reach the held loopback request')
            assert not self.idle_thread(client, params)
            self.send_quit_chord()
            self.wait(self.exited, 'native Ctrl+D did not disconnect the TUI during the active model turn')
            assert not self.idle_thread(client, params)
            print('Codex Ctrl+D exited the pane while its native model turn was still active', flush=True)
        finally:
            loop.release.set()
        self.wait(lambda: self.idle_thread(client, params), 'native turn did not finish after TUI disconnect')


class ShiftedQuitProbe(CodexNativeProbe):
    quit_chord = ('-H', *(f'{byte:02x}' for byte in b'\x1b[100:68;6u'))


class AltQuitProbe(CodexNativeProbe):
    quit_chord = ('-H', *(f'{byte:02x}' for byte in b'\x1b[100;7u'))


class AltLegacyQuitProbe(CodexNativeProbe):
    quit_chord = ('M-C-d',)


if __name__ == '__main__':
    options = {'--shifted-quit': ShiftedQuitProbe, '--alt-quit': AltQuitProbe, '--alt-legacy': AltLegacyQuitProbe,
               '--remapped-editor': RemappedEditorProbe, '--no-paste-burst': NoPasteBurstProbe,
               '--busy-exit': BusyQuitProbe}
    args = sys.argv[1:]
    variant = next((arg for arg in args if arg in options), None)
    isolated_run(options.get(variant, CodexNativeProbe), [arg for arg in args if arg != variant])
