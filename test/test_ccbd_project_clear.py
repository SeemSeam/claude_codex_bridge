from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from agents.config_loader import validate_project_config
from agents.config_loader_runtime.io_runtime.documents import parse_config_document_text


linux_only = pytest.mark.skipif(sys.platform != 'linux', reason='workers exist on Linux tmux only')


def _loaded_agents(text: str) -> dict[str, object]:
    path = Path('ccb.config')
    config = validate_project_config(parse_config_document_text(text, path=path), source_path=path)
    return dict(config.agents)


def _load_project_clear_module():
    # Avoid the existing ccbd.handlers package import cycle in this focused unit test.
    module_path = Path(__file__).resolve().parents[1] / 'lib' / 'ccbd' / 'handlers' / 'project_clear.py'
    spec = importlib.util.spec_from_file_location('ccbd_project_clear_for_test', module_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


project_clear = _load_project_clear_module()
build_project_clear_context_handler = project_clear.build_project_clear_context_handler


class _Registry:
    def __init__(self, runtimes: dict[str, object]) -> None:
        self._runtimes = runtimes

    def get(self, agent_name: str):
        return self._runtimes.get(agent_name)


class _FakeBackend:
    def __init__(self, *, socket_path: str | None = None, existing_panes: set[str] | None = None, dead_panes: set[str] | None = None) -> None:
        self.socket_path = socket_path
        self.existing_panes = existing_panes or {'%1', '%2'}
        self.dead_panes = dead_panes or set()
        self.calls: list[tuple[str, ...]] = []

    def pane_exists(self, pane_id: str) -> bool:
        return pane_id in self.existing_panes

    def is_pane_alive(self, pane_id: str) -> bool:
        return pane_id in self.existing_panes and pane_id not in self.dead_panes

    def _ensure_not_in_copy_mode(self, pane_id: str) -> None:
        self.calls.append(('copy-mode-quit', pane_id))

    def _tmux_run(self, args, *, check=False, capture=False):
        del check, capture
        self.calls.append(tuple(args))
        # A pane that dies mid-sequence is reflected on the next liveness probe.
        if args[:2] == ['send-keys', '-t'] and len(args) > 2 and args[2] in self.dead_panes:
            self.existing_panes.discard(args[2])


def _app(
    *,
    runtimes: dict[str, object],
    agents: dict[str, object] | None = None,
    dispatcher: object | None = None,
):
    app = SimpleNamespace(
        config=SimpleNamespace(agents=agents or {'agent1': object(), 'agent2': object()}),
        registry=_Registry(runtimes),
        project_namespace=SimpleNamespace(load=lambda: SimpleNamespace(tmux_socket_path='/tmp/tmux.sock')),
    )
    if dispatcher is not None:
        app.dispatcher = dispatcher
    return app


def test_project_clear_context_handler_sends_provider_clear_to_all_agent_panes(monkeypatch) -> None:
    backend = _FakeBackend()
    monkeypatch.setattr(project_clear, 'TmuxBackend', lambda *, socket_path: backend)
    handler = build_project_clear_context_handler(
        _app(
            runtimes={
                'agent1': SimpleNamespace(active_pane_id='%1', pane_id=None),
                'agent2': SimpleNamespace(active_pane_id=None, pane_id='%2'),
            }
        )
    )

    payload = handler({})

    assert payload['status'] == 'ok'
    assert payload['agent_names'] == ['agent1', 'agent2']
    assert payload['results'] == [
        {'agent': 'agent1', 'status': 'cleared', 'pane_id': '%1', 'command': '/clear', 'confirmed': 'input_delivered'},
        {'agent': 'agent2', 'status': 'cleared', 'pane_id': '%2', 'command': '/clear', 'confirmed': 'input_delivered'},
    ]
    assert backend.calls == [
        ('copy-mode-quit', '%1'),
        ('send-keys', '-t', '%1', 'C-u'),
        ('send-keys', '-t', '%1', '-l', '/clear'),
        ('send-keys', '-t', '%1', 'Enter'),
        ('copy-mode-quit', '%2'),
        ('send-keys', '-t', '%2', 'C-u'),
        ('send-keys', '-t', '%2', '-l', '/clear'),
        ('send-keys', '-t', '%2', 'Enter'),
    ]


def test_project_clear_context_handler_uses_new_for_pi(monkeypatch) -> None:
    backend = _FakeBackend(existing_panes={'%1'})
    monkeypatch.setattr(project_clear, 'TmuxBackend', lambda *, socket_path: backend)
    handler = build_project_clear_context_handler(
        _app(
            agents={'pi1': SimpleNamespace(provider='pi')},
            runtimes={'pi1': SimpleNamespace(active_pane_id='%1')},
        )
    )

    payload = handler({'agent_names': ['pi1']})

    assert payload['results'] == [
        {'agent': 'pi1', 'status': 'cleared', 'pane_id': '%1', 'command': '/new', 'confirmed': 'input_delivered'},
    ]
    assert backend.calls == [
        ('copy-mode-quit', '%1'),
        ('send-keys', '-t', '%1', 'C-u'),
        ('send-keys', '-t', '%1', '-l', '/new'),
        ('send-keys', '-t', '%1', 'Enter'),
    ]


def test_project_clear_context_handler_targets_requested_agents_once(monkeypatch) -> None:
    backend = _FakeBackend()
    monkeypatch.setattr(project_clear, 'TmuxBackend', lambda *, socket_path: backend)
    handler = build_project_clear_context_handler(
        _app(
            runtimes={
                'agent1': SimpleNamespace(active_pane_id='%1'),
                'agent2': SimpleNamespace(active_pane_id='%2'),
            }
        )
    )

    payload = handler({'agent_names': ['agent2', 'agent2']})

    assert payload['agent_names'] == ['agent2']
    assert payload['results'] == [
        {'agent': 'agent2', 'status': 'cleared', 'pane_id': '%2', 'command': '/clear', 'confirmed': 'input_delivered'},
    ]
    assert [call for call in backend.calls if call[:1] == ('send-keys',)] == [
        ('send-keys', '-t', '%2', 'C-u'),
        ('send-keys', '-t', '%2', '-l', '/clear'),
        ('send-keys', '-t', '%2', 'Enter'),
    ]


def test_project_clear_context_handler_delays_opencode_submit(monkeypatch) -> None:
    backend = _FakeBackend()
    monkeypatch.setattr(project_clear, 'TmuxBackend', lambda *, socket_path: backend)
    monkeypatch.setattr(
        project_clear.time,
        'sleep',
        lambda seconds: backend.calls.append(('sleep', str(seconds))),
    )
    handler = build_project_clear_context_handler(
        _app(
            agents={
                'opener': SimpleNamespace(provider='opencode'),
                'agent1': SimpleNamespace(provider='codex'),
            },
            runtimes={
                'opener': SimpleNamespace(active_pane_id='%1'),
                'agent1': SimpleNamespace(active_pane_id='%2'),
            },
        )
    )

    payload = handler({})

    assert payload['results'] == [
        {'agent': 'opener', 'status': 'cleared', 'pane_id': '%1', 'command': '/clear', 'confirmed': 'input_delivered'},
        {'agent': 'agent1', 'status': 'cleared', 'pane_id': '%2', 'command': '/clear', 'confirmed': 'input_delivered'},
    ]
    assert backend.calls == [
        ('copy-mode-quit', '%1'),
        ('send-keys', '-t', '%1', 'C-u'),
        ('send-keys', '-t', '%1', '-l', '/clear'),
        ('sleep', str(project_clear.OPENCODE_CLEAR_SUBMIT_DELAY_S)),
        ('send-keys', '-t', '%1', 'Enter'),
        ('copy-mode-quit', '%2'),
        ('send-keys', '-t', '%2', 'C-u'),
        ('send-keys', '-t', '%2', '-l', '/clear'),
        ('send-keys', '-t', '%2', 'Enter'),
    ]


def test_project_clear_context_handler_skips_missing_runtime_or_pane(monkeypatch) -> None:
    backend = _FakeBackend(existing_panes={'%1'})
    monkeypatch.setattr(project_clear, 'TmuxBackend', lambda *, socket_path: backend)
    handler = build_project_clear_context_handler(
        _app(
            runtimes={
                'agent1': SimpleNamespace(active_pane_id='%9', pane_id=None),
            }
        )
    )

    payload = handler({})

    assert payload['results'] == [
        {'agent': 'agent1', 'status': 'skipped', 'reason': 'pane_missing', 'pane_id': '%9'},
        {'agent': 'agent2', 'status': 'skipped', 'reason': 'runtime_missing'},
    ]
    assert backend.calls == []


def test_project_clear_context_handler_rejects_unknown_target() -> None:
    handler = build_project_clear_context_handler(_app(runtimes={}))

    with pytest.raises(ValueError, match='unknown agent: missing'):
        handler({'agent_names': ['missing']})


def test_project_clear_context_handler_blocks_active_or_queued_agent(monkeypatch) -> None:
    backend = _FakeBackend()
    monkeypatch.setattr(project_clear, 'TmuxBackend', lambda *, socket_path: backend)
    state = SimpleNamespace(
        active_job=lambda agent_name: 'job_active' if agent_name == 'agent1' else None,
        queue_depth=lambda agent_name: 2 if agent_name == 'agent1' else 0,
    )
    dispatcher = SimpleNamespace(
        _state=state,
        _has_outstanding_work=lambda agent_name: agent_name == 'agent1',
    )
    handler = build_project_clear_context_handler(
        _app(
            runtimes={'agent1': SimpleNamespace(active_pane_id='%1')},
            dispatcher=dispatcher,
        )
    )

    payload = handler({'agent_names': ['agent1']})

    assert payload['status'] == 'blocked'
    assert payload['results'] == [
        {
            'agent': 'agent1',
            'status': 'blocked',
            'reason': 'agent_has_outstanding_work',
            'active_job_id': 'job_active',
            'queue_depth': 2,
        }
    ]
    assert backend.calls == []


def test_project_clear_reports_failure_for_dead_pane(monkeypatch) -> None:
    """#346: a pane that exists but is dead cannot receive input or reset its
    provider context; clear must not report success for it."""
    backend = _FakeBackend(existing_panes={'%1'}, dead_panes={'%1'})
    monkeypatch.setattr(project_clear, 'TmuxBackend', lambda *, socket_path: backend)
    handler = build_project_clear_context_handler(
        _app(
            agents={'agent1': SimpleNamespace(provider='codex')},
            runtimes={'agent1': SimpleNamespace(active_pane_id='%1')},
        )
    )

    payload = handler({'agent_names': ['agent1']})

    assert payload['status'] == 'failed'
    assert payload['results'] == [
        {
            'agent': 'agent1',
            'status': 'failed',
            'reason': 'pane_dead',
            'pane_id': '%1',
        }
    ]
    assert backend.calls == []


def test_project_clear_reports_failure_when_pane_dies_during_sequence(monkeypatch) -> None:
    """#346: input delivery is not a confirmed reset. If the pane dies while
    the clear sequence is being sent, the clear did not happen."""
    # The pane exists and looks alive before the sequence; it dies after the
    # first send.
    backend = _FakeBackend(existing_panes={'%1'}, dead_panes={'%1'})
    backend.is_pane_alive = lambda pane_id: pane_id == '%1' and not backend.calls or (pane_id == '%1' and ('send-keys', '-t', '%1', 'C-u') not in backend.calls)
    monkeypatch.setattr(project_clear, 'TmuxBackend', lambda *, socket_path: backend)
    handler = build_project_clear_context_handler(
        _app(
            agents={'agent1': SimpleNamespace(provider='codex')},
            runtimes={'agent1': SimpleNamespace(active_pane_id='%1')},
        )
    )

    payload = handler({'agent_names': ['agent1']})

    assert payload['status'] == 'failed'
    assert payload['results'][0]['status'] == 'failed'
    assert payload['results'][0]['reason'] == 'pane_dead_after_input'
    assert payload['results'][0]['agent'] == 'agent1'


def test_project_clear_reports_transport_failure(monkeypatch) -> None:
    """#346: a failing send must surface as failed, never as cleared."""
    class _FailingBackend(_FakeBackend):
        def _tmux_run(self, args, *, check=False, capture=False):
            raise RuntimeError('tmux transport unavailable')

    backend = _FailingBackend()
    monkeypatch.setattr(project_clear, 'TmuxBackend', lambda *, socket_path: backend)
    handler = build_project_clear_context_handler(
        _app(
            agents={'agent1': SimpleNamespace(provider='codex')},
            runtimes={'agent1': SimpleNamespace(active_pane_id='%1')},
        )
    )

    payload = handler({'agent_names': ['agent1']})

    assert payload['status'] == 'failed'
    assert payload['results'] == [
        {
            'agent': 'agent1',
            'status': 'failed',
            'reason': 'tmux transport unavailable',
            'pane_id': '%1',
        }
    ]


def test_project_clear_dsh_rotates_native_session_without_pane_input(monkeypatch, tmp_path: Path) -> None:
    backend = _FakeBackend()
    monkeypatch.setattr(
        project_clear,
        'TmuxBackend',
        lambda *, socket_path: (_ for _ in ()).throw(
            AssertionError(f'DSH clear must not open tmux backend {socket_path}')
        ),
    )
    session_file = tmp_path / '.dsh-session'
    calls: list[Path] = []
    monkeypatch.setattr(
        'provider_backends.dsh.control.rotate_dsh_session',
        lambda path: calls.append(path) or {'context_generation': 4},
    )
    app = _app(
        agents={'dsh1': SimpleNamespace(provider='dsh')},
        runtimes={'dsh1': SimpleNamespace(session_file=str(session_file))},
    )
    app.project_namespace = SimpleNamespace(load=lambda: None)
    handler = build_project_clear_context_handler(app)

    payload = handler({'agent_names': ['dsh1']})

    assert payload['status'] == 'ok'
    assert payload['results'] == [
        {
            'agent': 'dsh1',
            'status': 'cleared',
            'provider': 'dsh',
            'command': 'native-session-rotate',
            'context_generation': 4,
        }
    ]
    assert calls == [session_file]
    assert backend.calls == []


@linux_only
def test_project_clear_blocks_auto_worker_pane_but_still_clears_ordinary_panes(monkeypatch) -> None:
    """A worker's pane only shows its status and reads no keyboard input, so a clear typed into
    it would be lost while looking delivered. The project ``auto`` default must refuse such an
    Agent before any key and leave ordinary panes as before."""
    backend = _FakeBackend()
    monkeypatch.setattr(project_clear, 'TmuxBackend', lambda *, socket_path: backend)
    handler = build_project_clear_context_handler(
        _app(
            agents=_loaded_agents('worker:codex, plain:gemini\n\n[residency]\ndefault_mode = "auto"\n'),
            runtimes={
                'worker': SimpleNamespace(active_pane_id='%1'),
                'plain': SimpleNamespace(active_pane_id='%2'),
            },
        )
    )

    payload = handler({})

    assert payload['status'] == 'blocked'
    assert payload['results'] == [
        {'agent': 'worker', 'status': 'blocked', 'reason': 'residency_worker_pane'},
        {'agent': 'plain', 'status': 'cleared', 'pane_id': '%2', 'command': '/clear', 'confirmed': 'input_delivered'},
    ]
    assert backend.calls == [
        ('copy-mode-quit', '%2'),
        ('send-keys', '-t', '%2', 'C-u'),
        ('send-keys', '-t', '%2', '-l', '/clear'),
        ('send-keys', '-t', '%2', 'Enter'),
    ]
