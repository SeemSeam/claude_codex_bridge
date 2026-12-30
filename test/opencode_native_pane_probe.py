"""Probe the installed OpenCode TUI's native composer through its plugin API."""
from __future__ import annotations

import json
import os
import shlex
import socket
import subprocess
from time import monotonic, sleep
from urllib.request import urlopen

from omp_worker_fixture import isolated_run
from residency_loopback import Loopback
import residency_models


OBSERVE = '''import { existsSync, readFileSync, renameSync, unlinkSync, writeFileSync } from "node:fs";

export default {
  id: "ccb-native-fixture",
  async tui(api, options) {
    let composer;
    let sessionID;
    let disabled = true;
    function prompt(props, id) {
      return api.ui.Prompt({
        get sessionID() { return id?.(); },
        get visible() { return props.visible; },
        get disabled() {
          disabled = Boolean(props.disabled);
          return disabled;
        },
        get onSubmit() { return props.on_submit; },
        ref(value) {
          composer = value;
          sessionID = id?.();
          props.ref?.(value);
        },
        get right() {
          return id
            ? api.ui.Slot({ name: "session_prompt_right", session_id: id() })
            : api.ui.Slot({ name: "home_prompt_right" });
        },
      });
    }
    api.slots.register({
      slots: {
        home_prompt(_ctx, props) { return prompt(props); },
        session_prompt(_ctx, props) { return prompt(props, () => props.session_id); },
      }
    });
    const timer = setInterval(() => {
      if (!composer?.current || !api.state.ready) return;
      const draft = composer.current.input.length > 0 || composer.current.parts.length > 0;
      const active = sessionID ? api.state.session.status(sessionID)?.type : null;
      const dialog = api.ui.dialog.open;
      writeFileSync(options.out + ".tmp", JSON.stringify({
        sessionID, draft, disabled, focused: composer.focused, dialog, active,
      }));
      renameSync(options.out + ".tmp", options.out);
      const request = options.out + ".exit";
      if (!existsSync(request)) return;
      const expected = readFileSync(request, "utf8");
      unlinkSync(request);
      const idle = sessionID === expected && !draft && !dialog && !disabled
        && composer.focused && (!active || active === "idle");
      writeFileSync(request + ".result", idle ? "exit" : "blocked");
      if (idle) api.keymap.dispatchCommand("app.exit");
    }, 40);
    api.lifecycle.onDispose(() => clearInterval(timer));
  },
};
'''


class OpenCodeNativeProbe:
    def __init__(self, root, _loop):
        self.root = root
        self.project = root / 'project'
        self.report = root / 'editor.json'
        self.base = ['tmux', '-f', '/dev/null', '-S', str(root / 'tmux.sock')]

    def run(self):
        self.project.mkdir()
        loop = Loopback()
        loop.install(residency_models)
        loop.declare('beta', residency_models.PROTOCOLS['opencode'])
        try:
            self.probe(loop)
        finally:
            subprocess.run([*self.base, 'kill-server'], cwd=self.root, capture_output=True, timeout=4)
            loop.shutdown()
            loop.server_close()

    def probe(self, loop):
        model_config = self.root / 'opencode.json'
        model_config.write_text(json.dumps(residency_models.opencode_config(loop.url('beta') + '/v1')))
        plugin = self.root / 'native-probe.js'
        plugin.write_text(OBSERVE)
        tui_config = self.root / 'tui.json'
        tui_config.write_text(json.dumps({'plugin': [[str(plugin), {'out': str(self.report)}]]}))
        with socket.socket() as reserved:
            reserved.bind(('127.0.0.1', 0))
            port = reserved.getsockname()[1]
        self.url = f'http://127.0.0.1:{port}'
        command = ['env', f'OPENCODE_CONFIG={model_config}', f'OPENCODE_TUI_CONFIG={tui_config}',
                   'opencode', '--port', str(port), str(self.project)]
        self.pane = self.tmux('new-session', '-d', '-P', '-F', '#{pane_id}', '-s', 'fixture',
                              '-x', '110', '-y', '32', '-c', str(self.project), shlex.join(command)).strip()
        self.tmux('set-option', '-p', '-t', self.pane, 'remain-on-exit', 'on')
        self.wait(lambda: self.editor().get('focused'), 'OpenCode plugin did not observe a native composer')
        prompt = 'ccb-opencode-native-baseline'
        loop.expect('beta', prompt)
        self.type(prompt)
        self.wait(lambda: self.editor().get('draft') is True, 'OpenCode plugin did not observe the typed prompt')
        self.tmux('send-keys', '-t', self.pane, 'Enter')
        self.wait(lambda: loop.history('beta', 'task'), 'native turn did not reach the loopback model')
        self.wait(lambda: 'local confirmation' in self.screen(), 'native answer not visible')
        session_id = self.wait(lambda: self.editor().get('sessionID'), 'no session-bound native editor')
        self.wait(lambda: self.editor().get('draft') is False and self.idle(session_id), 'native turn did not settle')
        history = self.request(f'/session/{session_id}/message')
        unsent = 'ccb-unsent-opencode-draft'
        loop.expect('beta', unsent)
        self.type(unsent)
        self.wait(lambda: self.editor().get('draft') is True and unsent in self.screen(), 'draft was not observed')
        assert self.editor()['sessionID'] == session_id and self.idle(session_id)
        assert self.request(f'/session/{session_id}/message') == history
        assert self.request_exit(session_id) == 'blocked'
        self.tmux('send-keys', '-t', self.pane, 'C-p')
        self.wait(lambda: self.editor().get('dialog') is True, 'OpenCode plugin did not observe the command dialog')
        assert self.request_exit(session_id) == 'blocked'
        self.tmux('send-keys', '-t', self.pane, 'Escape')
        self.wait(lambda: not self.editor().get('dialog') and self.editor().get('focused'), 'composer did not regain focus')
        self.tmux('send-keys', '-t', self.pane, 'C-u')
        self.wait(lambda: self.editor().get('draft') is False, 'editor did not clear the draft')
        assert self.request_exit(session_id) == 'exit'
        self.wait(lambda: self.tmux('display-message', '-p', '-t', self.pane, '#{pane_dead}') == '1\n',
                  'OpenCode did not exit through its native command')
        assert self.tmux('display-message', '-p', '-t', self.pane, '#{pane_dead_status}').strip() == '0'
        self.report.unlink()
        self.tmux('respawn-pane', '-t', self.pane, shlex.join([*command, '--session', session_id]))
        self.wait(lambda: self.editor().get('sessionID') == session_id and self.editor().get('focused'),
                  'exact native OpenCode session did not reopen')
        assert self.request(f'/session/{session_id}/message') == history
        assert all(unsent not in call.seen for call in loop.history('beta'))
        print('OpenCode plugin proved native draft and dialog state, cooperative exit, and exact reopen', flush=True)

    def request_exit(self, session_id):
        request = self.report.with_suffix('.json.exit')
        result = request.with_suffix('.exit.result')
        result.unlink(missing_ok=True)
        pending = request.with_suffix('.exit.tmp')
        pending.write_text(session_id)
        pending.replace(request)
        self.wait(result.exists, 'OpenCode plugin did not answer the exit request')
        return result.read_text()

    def editor(self):
        try:
            return json.loads(self.report.read_bytes())
        except (FileNotFoundError, ValueError):
            return {}

    def idle(self, session_id):
        return self.request('/session/status').get(session_id, {'type': 'idle'})['type'] == 'idle'

    def request(self, path):
        with urlopen(self.url + path, timeout=4) as response:
            return json.load(response)

    def type(self, text):
        self.tmux('send-keys', '-t', self.pane, '-l', text)

    def screen(self):
        return self.tmux('capture-pane', '-p', '-t', self.pane)

    def tmux(self, *args):
        return subprocess.check_output([*self.base, *args], cwd=self.root, text=True, timeout=4)

    def wait(self, condition, label):
        deadline = monotonic() + 25
        while monotonic() < deadline:
            if value := condition():
                return value
            sleep(.05)
        raise AssertionError(f'{label}\n{self.screen()[-1800:]}')


if __name__ == '__main__':
    isolated_run(OpenCodeNativeProbe)
