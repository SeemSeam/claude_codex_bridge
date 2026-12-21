"""``preserve_ordinary_agents``: the Agents an implicit project ``auto`` leaves ordinary."""
from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import sys

import pytest

from agents.config_loader_runtime.defaults_runtime.project import build_default_agent_spec
from agents.config_loader_runtime.residency_history import (
    _HIBERNATION_RECORD,
    _RESIDENCY_GUARD,
    _WORKER_RECORD_KEYS,
    preserve_ordinary_agents,
)
from agents.models import IMPLICIT_RESIDENCY, AgentSpec
from agents.models_runtime.config_runtime.residency import resolve_agent_residency
from agents.models_runtime.enums import RuntimeMode
from agents.store import AgentSpecStore
from provider_backends.residency import policy
from provider_core.pathing import session_filename_for_agent
from storage.paths import PathLayout

pytestmark = pytest.mark.skipif(sys.platform != 'linux', reason='workers exist on Linux tmux only')

ENV = policy.ENV_NAME
LEGACY = policy.LEGACY_OMP_ENV_NAME
_WORKER_EVIDENCE = (
    'hibernation',
    'dangling hibernation symlink',
    'guard',
    'guard of another provider',
    'symlinked guard',
    *('sidecar ' + key for key in _WORKER_RECORD_KEYS),
)
_UNPROVABLE = (
    'spec symlink',
    'spec corrupt',
    'spec not an object',
    'spec without env',
    'agent dir symlink',
    'agents dir symlink',
    'sidecar symlink',
    'sidecar corrupt',
    'runtime symlink',
    'runtime corrupt',
    'provider-state symlink',
    'file where a provider state is expected',
)


@pytest.fixture(autouse=True)
def _project_placement(monkeypatch: pytest.MonkeyPatch) -> None:
    # Where the runtime state lives, and no interactive start override keeping an Agent off the default.
    monkeypatch.delenv('CCB_RUNTIME_STATE_HOME', raising=False)
    monkeypatch.delenv('PI_START_CMD', raising=False)
    monkeypatch.delenv('OMP_START_CMD', raising=False)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / 'repo'
    (root / '.ccb').mkdir(parents=True)
    return root


def _agent(name: str, provider: str = 'pi', **env: str) -> AgentSpec:
    """The Agent as the loader hands it over under the implicit default: ``auto`` inherited."""
    return resolve_agent_residency(
        replace(build_default_agent_spec(name=name, provider=provider), env=env),
        residency=IMPLICIT_RESIDENCY,
    )


def _ordinary(name: str, provider: str = 'pi', **env: str) -> AgentSpec:
    """The spec a start of an ordinary pane saves."""
    return replace(build_default_agent_spec(name=name, provider=provider), env=env)


def _write(path: Path, payload: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding='utf-8')
    return path


def _sidecar(layout: PathLayout, name: str, provider: str = 'pi', **payload: object) -> Path:
    return _write(layout.ccb_dir / session_filename_for_agent(provider, name), {'agent_name': name, **payload})


def _started(layout: PathLayout, spec: AgentSpec, **records: object) -> None:
    """What a start leaves behind: the saved spec, a restore record and a session sidecar."""
    AgentSpecStore(layout).save(spec)
    _write(layout.agent_dir(spec.name) / 'restore.json', {'record_type': 'agent_restore_state', 'restore_mode': 'auto'})
    _sidecar(layout, spec.name, spec.provider, ccb_session_id=f'ccb-{spec.name}-1', **records)


def _snapshot(root: Path) -> dict[str, object]:
    return {
        str(path.relative_to(root)): (
            ('link', os.readlink(path)) if path.is_symlink()
            else ('dir',) if path.is_dir()
            else ('file', path.read_bytes())
        )
        for path in sorted(root.rglob('*'))
    }


def test_no_root_and_no_project_state_leave_the_default_alone(project: Path) -> None:
    coder = _agent('coder')

    assert preserve_ordinary_agents(None, {'coder': coder}) == ()
    assert preserve_ordinary_agents(project, {'coder': coder, 'helper': _agent('helper')}) == ()
    assert list((project / '.ccb').iterdir()) == []


@pytest.mark.parametrize('inherited', [False, True])
def test_a_saved_ordinary_spec_keeps_the_agent_ordinary(project: Path, inherited: bool) -> None:
    AgentSpecStore(PathLayout(project)).save(_ordinary('coder', FOO='bar'))
    coder, fresh = _ordinary('coder', FOO='bar'), build_default_agent_spec(name='fresh', provider='pi')
    if inherited:
        coder, fresh = _agent('coder', FOO='bar'), _agent('fresh')

    assert preserve_ordinary_agents(project, {'fresh': fresh, 'coder': coder}) == ('coder',)


@pytest.mark.parametrize(('saved', 'provider'), [('auto', 'pi'), ('ondemand', 'pi'), ('legacy', 'omp')])
@pytest.mark.parametrize('beside', [(), ('runtime', 'restore'), ('native sidecar',)])
def test_a_saved_worker_spec_stays_a_worker_whatever_lies_beside_it(
    project: Path, saved: str, provider: str, beside: tuple[str, ...],
) -> None:
    layout = PathLayout(project)
    spec = {
        'auto': _agent('coder', provider),  # the effective env the store writes
        'ondemand': _ordinary('coder', provider, **{ENV: 'ondemand'}),
        'legacy': _ordinary('coder', provider, **{LEGACY: '1'}),
    }[saved]
    AgentSpecStore(layout).save(spec)
    if 'runtime' in beside:
        _write(layout.agent_runtime_path('coder'), {'managed_by': 'ccbd'})
        _write(layout.agent_restore_path('coder'), {'restore_mode': 'auto', 'conversation_summary': 'kept'})
    if 'native sidecar' in beside:
        _sidecar(layout, 'coder', provider, ccb_session_id='ccb-coder-1')

    assert preserve_ordinary_agents(project, {'coder': _agent('coder', provider)}) == ()


@pytest.mark.parametrize('mode', ['always', '', 'sometimes'])
def test_a_saved_explicit_always_or_an_unreadable_mode_is_an_ordinary_past(project: Path, mode: str) -> None:
    AgentSpecStore(PathLayout(project)).save(_ordinary('coder', **{ENV: mode}))

    assert preserve_ordinary_agents(project, {'coder': _agent('coder')}) == ('coder',)


def test_a_saved_worker_spec_is_never_compared_with_the_loaded_one(project: Path) -> None:
    # Another record entirely, and a guard bound to it: resuming is the supervisor's decision.
    layout = PathLayout(project)
    AgentSpecStore(layout).save(replace(_agent('coder', FOO='old'), labels=('old',)))
    _write(layout.agent_dir('coder') / 'provider-state' / 'pi' / _RESIDENCY_GUARD, {'signature': 'another-record'})

    assert preserve_ordinary_agents(project, {'coder': _agent('coder')}) == ()


@pytest.mark.parametrize('evidence', _WORKER_EVIDENCE)
def test_worker_records_without_a_spec_are_not_downgraded_to_a_fresh_pane(
    project: Path, tmp_path: Path, evidence: str,
) -> None:
    layout = PathLayout(project)
    provider = 'omp' if 'omp_worker' in evidence else 'pi'
    agent_dir = layout.agent_dir('coder')
    _write(agent_dir / 'runtime.json', {'managed_by': 'ccbd'})
    if evidence == 'hibernation':
        record = _write(agent_dir / _HIBERNATION_RECORD, {'binding': {}})
    elif evidence == 'dangling hibernation symlink':
        record = agent_dir / _HIBERNATION_RECORD
        os.symlink(tmp_path / 'nowhere.json', record)
    elif evidence == 'guard':
        record = _write(agent_dir / 'provider-state' / provider / _RESIDENCY_GUARD, {'session_id': 's1'})
    elif evidence == 'guard of another provider':
        record = _write(agent_dir / 'provider-state' / 'codex' / _RESIDENCY_GUARD, {'session_id': 's1'})
    elif evidence == 'symlinked guard':
        record = agent_dir / 'provider-state' / provider / _RESIDENCY_GUARD
        record.parent.mkdir(parents=True)
        os.symlink(tmp_path / 'nowhere.json', record)
    else:
        record = _sidecar(layout, 'coder', provider, **{evidence.removeprefix('sidecar '): 'abc'})
    agents = {'coder': _agent('coder', provider)}
    assert preserve_ordinary_agents(project, agents) == ()

    # The worker record alone kept it a worker; without it the ordinary runtime record counts.
    record.unlink()
    assert preserve_ordinary_agents(project, agents) == ('coder',)


@pytest.mark.parametrize('record', ['runtime', 'restore', 'sidecar'])
def test_an_ordinary_past_without_a_spec_is_kept(project: Path, record: str) -> None:
    layout = PathLayout(project)
    if record == 'sidecar':
        _sidecar(layout, 'coder', ccb_session_id='ccb-coder-1')
    elif record == 'runtime':
        _write(layout.agent_runtime_path('coder'), {'managed_by': 'tmux'})
    else:
        _write(
            layout.agent_restore_path('coder'),
            {'restore_mode': 'auto', 'conversation_summary': 'bootstrap placeholder'},
        )

    assert preserve_ordinary_agents(project, {'coder': _agent('coder')}) == ('coder',)


def test_empty_directories_and_empty_records_are_no_past(project: Path) -> None:
    layout = PathLayout(project)
    agent_dir = layout.agent_dir('coder')
    (agent_dir / 'provider-state' / 'pi' / 'home').mkdir(parents=True)
    _write(agent_dir / 'runtime.json', {})
    _write(
        agent_dir / 'restore.json',
        {'last_checkpoint': None, 'conversation_summary': '', 'open_tasks': [], 'files_touched': []},
    )
    (layout.agent_dir('helper') / 'logs').mkdir(parents=True)
    agents = {'coder': _agent('coder'), 'helper': _agent('helper')}

    assert preserve_ordinary_agents(project, agents) == ()


@pytest.mark.parametrize('broken', _UNPROVABLE)
def test_records_that_cannot_be_inspected_keep_the_agent_ordinary(
    project: Path, tmp_path: Path, broken: str,
) -> None:
    layout = PathLayout(project)
    agent_dir = layout.agent_dir('coder')
    # Where a real record sits behind a symlink it is a worker's: never read, so never counted.
    worker_spec = _write(tmp_path / 'worker.json', _agent('coder').to_record())
    if broken == 'agents dir symlink':
        os.symlink(tmp_path / 'elsewhere', layout.agents_dir)
    elif broken == 'agent dir symlink':
        agent_dir.parent.mkdir(parents=True)
        os.symlink(_write(tmp_path / 'elsewhere' / _HIBERNATION_RECORD, {'binding': {}}).parent, agent_dir)
    else:
        agent_dir.mkdir(parents=True)
        sidecar = layout.ccb_dir / session_filename_for_agent('pi', 'coder')
        if broken == 'spec symlink':
            os.symlink(worker_spec, layout.agent_spec_path('coder'))
        elif broken == 'spec corrupt':
            layout.agent_spec_path('coder').write_text('{"env": ', encoding='utf-8')
        elif broken == 'spec not an object':
            layout.agent_spec_path('coder').write_text('[]', encoding='utf-8')
        elif broken == 'spec without env':
            _write(layout.agent_spec_path('coder'), {'schema_version': 2, 'record_type': 'agent_spec', 'name': 'coder'})
        elif broken == 'sidecar symlink':
            os.symlink(worker_spec, sidecar)
        elif broken == 'sidecar corrupt':
            sidecar.write_text('{not json', encoding='utf-8')
        elif broken == 'runtime symlink':
            os.symlink(worker_spec, agent_dir / 'runtime.json')
        elif broken == 'runtime corrupt':
            (agent_dir / 'runtime.json').write_text('n/a', encoding='utf-8')
        elif broken == 'provider-state symlink':
            os.symlink(tmp_path / 'elsewhere', agent_dir / 'provider-state')
        else:
            (agent_dir / 'provider-state').mkdir()
            (agent_dir / 'provider-state' / 'pi').write_text('not a directory', encoding='utf-8')

    assert preserve_ordinary_agents(project, {'coder': _agent('coder')}) == ('coder',)


def test_only_agents_the_implicit_default_would_move_are_counted(project: Path) -> None:
    layout = PathLayout(project)
    loaded = {
        'coder': _agent('coder'),
        'pinned': _agent('pinned', **{ENV: 'always'}),
        'own': _agent('own', **{ENV: 'auto'}),
        'legacy': _agent('legacy', 'omp', **{LEGACY: '1'}),
        'optout': _agent('optout', 'omp', **{LEGACY: '0'}),
        'templated': replace(_agent('templated'), provider_command_template='{command} --debug'),
        'desk': replace(_agent('desk'), role='agentroles.ccb_frontdesk'),
        'external': replace(_agent('external'), runtime_mode=RuntimeMode.HEADLESS),
        'silent': replace(_agent('silent'), dispatch_disabled=True),
        'gemini': _agent('gemini', 'gemini'),
    }
    for spec in loaded.values():
        AgentSpecStore(layout).save(replace(spec, env=spec.explicit_env()))

    assert preserve_ordinary_agents(project, loaded) == ('coder',)


def test_an_agent_the_implicit_default_would_refuse_is_not_counted(
    project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The loader keeps such an Agent ordinary by itself, whatever history it holds.
    AgentSpecStore(PathLayout(project)).save(_ordinary('coder'))
    coder = _agent('coder')
    monkeypatch.setenv('PI_START_CMD', 'pi --session /tmp/kept')

    assert preserve_ordinary_agents(project, {'coder': coder}) == ()


def test_nothing_is_written(project: Path, tmp_path: Path) -> None:
    layout = PathLayout(project)
    _started(layout, _ordinary('coder'))
    _started(layout, _agent('worker'), ccb_worker_signature='abc')
    layout.agent_dir('stray').mkdir(parents=True)
    os.symlink(tmp_path / 'nowhere.json', layout.agent_spec_path('stray'))
    before = _snapshot(project)
    agents = {'coder': _agent('coder'), 'worker': _agent('worker'), 'stray': _agent('stray')}

    assert preserve_ordinary_agents(project, agents) == ('coder', 'stray')
    assert preserve_ordinary_agents(project, agents) == ('coder', 'stray')
    assert _snapshot(project) == before


def test_relocated_runtime_state_is_read_through_the_layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('CCB_RUNTIME_STATE_HOME', str(tmp_path / 'state'))
    project = tmp_path / 'repo'
    (project / '.ccb').mkdir(parents=True)
    layout = PathLayout(project)
    assert layout.runtime_state_root != layout.ccb_dir
    AgentSpecStore(layout).save(_ordinary('coder'))
    _sidecar(layout, 'helper')
    agents = {'coder': _agent('coder'), 'helper': _agent('helper'), 'fresh': _agent('fresh')}

    assert preserve_ordinary_agents(project, agents) == ('coder', 'helper')
    assert not (project / '.ccb' / 'agents').exists()


def test_another_host_moves_nothing_and_reads_nothing(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    AgentSpecStore(PathLayout(project)).save(_ordinary('coder'))
    coder = _agent('coder')
    monkeypatch.setattr(sys, 'platform', 'darwin')

    assert preserve_ordinary_agents(project, {'coder': coder}) == ()


def test_worker_record_names_match_the_runtime() -> None:
    from ccbd.services.dispatcher_runtime.residency_runtime import managed
    from ccbd.worker_lifecycle import WORKER_RECORD_KEYS
    from provider_backends.residency import launcher

    assert _WORKER_RECORD_KEYS == WORKER_RECORD_KEYS
    assert set(launcher.SIDECAR_KEYS) <= set(_WORKER_RECORD_KEYS)
    assert _RESIDENCY_GUARD == managed.GUARD_NAME == launcher.MANAGED_GUARD
