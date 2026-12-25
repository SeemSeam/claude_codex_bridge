"""``[residency]`` contract: validation, project default inherited into effective env, roundtrip."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import json
import sys

import pytest

from agents.config_loader import (
    CONFIG_SOURCE_USER,
    ConfigValidationError,
    build_default_project_config,
    load_project_config,
    render_default_project_config_text,
    render_project_config_text,
    validate_project_config,
)
from agents.config_identity import project_config_identity_payload
from agents.config_loader_runtime.dynamic_agent_overlays import apply_dynamic_agent_overlays
from agents.config_loader_runtime.io_runtime.documents import parse_config_document_text
from agents.config_loader_runtime.loop_overlays import apply_loop_capacity_overlays
from agents.models import ProjectConfig, ResidencyConfig
from agents.store import _agent_spec_from_record
from provider_backends.residency import policy
from storage.paths import PathLayout

ENV = policy.ENV_NAME
LEGACY = policy.LEGACY_OMP_ENV_NAME
linux_only = pytest.mark.skipif(sys.platform != 'linux', reason='workers exist on Linux tmux only')
HISTORY = 'agents.config_loader_runtime.residency_history.preserve_ordinary_agents'


def _load(text: str) -> ProjectConfig:
    path = Path('ccb.config')
    document = parse_config_document_text(text, path=path)
    return validate_project_config(document, source_path=path)


def _write_generated_agents(tmp_path: Path) -> Path:
    state_root = PathLayout(tmp_path).runtime_state_root / 'runtime'
    (state_root / 'agents' / 'coder').mkdir(parents=True)
    (state_root / 'agents' / 'coder' / 'lifecycle.json').write_text(
        json.dumps({'agent': 'coder', 'provider': 'codex', 'lifecycle_state': 'visible'}), encoding='utf-8'
    )
    (state_root / 'loops' / 'loop-1').mkdir(parents=True)
    (state_root / 'loops' / 'loop-1' / 'capacity.json').write_text(
        json.dumps(
            {
                'loop_capacity_status': 'ensured',
                'agents': [{'name': 'reviewer', 'provider': 'codex', 'state': 'visible'}],
            }
        ),
        encoding='utf-8',
    )
    return tmp_path


@linux_only
def test_project_default_and_thresholds_reach_the_eligible_agent() -> None:
    config = _load(
        f'''worker:codex

[residency]
default_mode = "auto"
idle_s = 120
min_resident_s = 0
probe_interval_s = 3600
'''
    )

    assert config.residency == ResidencyConfig(default_mode='auto', idle_s=120, probe_interval_s=3600)
    assert config.residency.default_mode_explicit is True
    # Everything the text wrote comes back; an explicit project default is not the implicit one.
    assert config.residency.to_config_dict() == {
        'default_mode': 'auto', 'idle_s': 120, 'probe_interval_s': 3600,
    }
    # The retired minimum reached the parser, then stopped there: no field, no record, no render.
    assert config.residency.explicit_keys == ('default_mode', 'idle_s', 'probe_interval_s')
    assert 'min_resident_s' not in render_project_config_text(config)
    worker = config.agents['worker']
    assert worker.env == {ENV: 'auto'}
    assert policy.mode(worker) == 'auto'
    assert worker.inherited_env_keys == (ENV,)
    assert worker.explicit_env() == {}
    assert worker.implicit_residency is False
    assert config.residency_preserved == ()


@linux_only
def test_explicit_agent_env_and_legacy_worker_key_beat_the_project_default() -> None:
    config = _load(
        f'''worker:codex, pinned:codex, legacy:omp, optout:omp, desk:codex

[residency]
default_mode = "ondemand"

[agents.worker.env]
{ENV} = "auto"

[agents.pinned.env]
{ENV} = "always"

[agents.legacy.env]
{LEGACY} = "1"

[agents.optout.env]
{LEGACY} = "0"

[agents.desk]
role = "agentroles.ccb_frontdesk"

[agents.desk.env]
{ENV} = "auto"
'''
    )
    agents = config.agents

    assert agents['worker'].env == {ENV: 'auto'}
    assert agents['pinned'].env == {ENV: 'always'}
    assert policy.mode(agents['pinned']) == 'always'
    assert agents['legacy'].env == {LEGACY: '1'}
    assert policy.mode(agents['legacy']) == 'auto'
    assert agents['optout'].env == {LEGACY: '0'}
    assert policy.mode(agents['optout']) == 'always'
    # Frontdesk stays an ordinary pane, and its explicit value is left alone.
    assert agents['desk'].env == {ENV: 'auto'}
    assert policy.mode(agents['desk']) == 'always'
    assert all(spec.inherited_env_keys == () for spec in agents.values())
    assert all(spec.implicit_residency is False for spec in agents.values())


@linux_only
@pytest.mark.parametrize('table', ['[residency]\ndefault_mode = "auto"\n\n', ''])
def test_ineligible_agents_keep_an_ordinary_pane(table: str) -> None:
    config = _load(
        f'''frontdesk:codex, desk:codex, external:codex, silent:codex, templated:codex, gemini:gemini

{table}[agents.desk]
role = "agentroles.ccb_frontdesk"

[agents.external]
runtime_mode = "headless"

[agents.silent]
dispatch_disabled = true

[agents.templated]
provider_command_template = "{{command}} --debug"
'''
    )

    for name, spec in config.agents.items():
        assert ENV not in spec.env, name
        assert policy.mode(spec) == 'always', name
        assert spec.implicit_residency is False, name


def test_explicit_always_and_the_builtin_default_inherit_nothing() -> None:
    off = _load('worker:codex\n\n[residency]\ndefault_mode = "always"\n')
    assert off.residency == ResidencyConfig(default_mode='always')
    assert 'CCB_RESIDENCY' not in off.agents['worker'].env
    assert off.agents['worker'].implicit_residency is False
    assert '[residency]\ndefault_mode = "always"\n' in render_project_config_text(off)
    assert _load(render_project_config_text(off)).residency == off.residency

    # A hand-built ProjectConfig never resolves the implicit default: only validation does.
    builtin = build_default_project_config()
    assert builtin.residency is None
    assert builtin.agents['demo'].env == {}
    assert '[residency]' not in render_default_project_config_text()
    assert 'CCB_RESIDENCY' not in render_default_project_config_text()


@linux_only
def test_absent_section_inherits_the_implicit_auto_without_a_table() -> None:
    config = _load('worker:codex\n')

    assert config.residency is None
    assert config.residency_preserved == ()
    worker = config.agents['worker']
    assert worker.env == {ENV: 'auto'}
    assert worker.inherited_env_keys == (ENV,)
    assert worker.explicit_env() == {}
    # Provenance of the implicit default, carried on the spec and never in a record.
    assert worker.implicit_residency is True
    assert policy.mode(worker) == 'auto'
    assert 'implicit_residency' not in worker.to_record()
    assert 'residency' not in config.to_record()
    # The original text is kept: nothing is written back.
    assert render_project_config_text(config) == 'worker:codex\n'

    # The config UI canonicalizes through dataclasses.replace; the inherited mode must survive it.
    replaced = replace(config, windows_explicit=True)
    assert replaced.residency is None
    assert replaced.agents['worker'] == worker
    assert ENV not in render_project_config_text(replaced)


@linux_only
def test_configured_demo_omp_is_a_worker_by_default() -> None:
    config = _load('demo:omp\n')

    assert config.residency is None
    demo = config.agents['demo']
    assert demo.env == {ENV: 'auto'}
    assert demo.implicit_residency is True
    assert policy.mode(demo) == 'auto'


@linux_only
def test_user_default_demo_is_resolved_for_the_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / 'home'
    project_root = tmp_path / 'repo'
    project_root.mkdir()
    monkeypatch.setenv('HOME', str(home))
    (home / '.ccb').mkdir(parents=True)
    (home / '.ccb' / 'ccb.config').write_text('demo:omp\n', encoding='utf-8')
    seen: list[object] = []
    monkeypatch.setattr(HISTORY, lambda root, agents: seen.append(root) or ('demo',))

    loaded = load_project_config(project_root)

    assert loaded.source_kind == CONFIG_SOURCE_USER
    config = loaded.config
    assert config.residency is None
    # The user default runs in the project: its sessions are what decides an ordinary Agent.
    assert seen == [project_root.expanduser().resolve()]
    assert config.residency_preserved == ('demo',)
    assert config.agents['demo'].env == {}
    assert policy.mode(config.agents['demo']) == 'always'


@linux_only
def test_user_default_demo_without_history_inherits_auto(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / 'home'
    project_root = tmp_path / 'repo'
    project_root.mkdir()
    monkeypatch.setenv('HOME', str(home))
    (home / '.ccb').mkdir(parents=True)
    (home / '.ccb' / 'ccb.config').write_text('demo:omp\n', encoding='utf-8')

    config = load_project_config(project_root).config

    assert config.residency is None
    assert config.residency_preserved == ()
    assert config.agents['demo'].env == {ENV: 'auto'}
    assert config.agents['demo'].implicit_residency is True


def test_user_default_roles_still_resolve_from_the_global_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / 'home'
    project_root = tmp_path / 'repo'
    project_root.mkdir()
    monkeypatch.setenv('HOME', str(home))
    role = 'agentroles.ccb_frontdesk'
    global_store = tmp_path / 'global-roles'
    monkeypatch.setenv('AGENT_ROLES_STORE', str(global_store))
    for store, default_name in ((global_store, 'frontdesk'), (project_root / 'roles', 'local_desk')):
        manifest = store / 'installed' / role / 'current' / 'role.toml'
        manifest.parent.mkdir(parents=True)
        manifest.write_text(
            'schema = "rolepack/v1"\n'
            f'id = "{role}"\n'
            'version = "0.1.0"\n\n'
            '[identity]\n'
            f'default_agent_name = "{default_name}"\n',
            encoding='utf-8',
        )
    (home / '.ccb').mkdir(parents=True)
    (home / '.ccb' / 'ccb.config').write_text(f'{role}:codex\n', encoding='utf-8')

    config = load_project_config(project_root).config

    # A project only lends its sessions to the user default: its roles never resolve there.
    assert tuple(config.agents) == ('frontdesk',)
    assert config.agents['frontdesk'].role == role


@linux_only
def test_implicit_default_mixed_providers_and_explicit_values() -> None:
    config = _load(
        f'''worker:codex, helper:claude, analyst:gemini, bot:omp, pinned:codex, lazy:codex, legacy:omp, optout:omp

[agents.pinned.env]
{ENV} = "always"

[agents.lazy.env]
{ENV} = "ondemand"

[agents.legacy.env]
{LEGACY} = "1"

[agents.optout.env]
{LEGACY} = "0"
'''
    )
    agents = config.agents

    assert config.residency is None
    assert agents['worker'].env == {ENV: 'auto'}
    assert agents['helper'].env == {ENV: 'auto'}
    assert agents['bot'].env == {ENV: 'auto'}
    assert agents['worker'].implicit_residency is True
    assert agents['bot'].implicit_residency is True
    # A Provider without a verified driver keeps an ordinary pane.
    assert ENV not in agents['analyst'].env
    assert policy.mode(agents['analyst']) == 'always'
    # Whatever the Agent says itself wins, in either direction.
    assert agents['pinned'].env == {ENV: 'always'}
    assert policy.mode(agents['pinned']) == 'always'
    assert agents['lazy'].env == {ENV: 'ondemand'}
    assert policy.mode(agents['lazy']) == 'ondemand'
    assert agents['legacy'].env == {LEGACY: '1'}
    assert policy.mode(agents['legacy']) == 'auto'
    assert agents['optout'].env == {LEGACY: '0'}
    assert policy.mode(agents['optout']) == 'always'
    for name in ('analyst', 'pinned', 'lazy', 'legacy', 'optout'):
        assert agents[name].inherited_env_keys == (), name
        assert agents[name].implicit_residency is False, name

    text = render_project_config_text(config)
    assert text.count(ENV) == 2
    assert f'{ENV} = "always"' in text
    assert f'{ENV} = "ondemand"' in text
    assert LEGACY in text
    assert _load(text).to_record() == config.to_record()


@linux_only
def test_only_the_implicit_default_stays_away_from_a_launch_the_worker_would_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('CODEX_START_CMD', 'codex --yolo')

    # An interactive start override keeps an Agent off the implicit default...
    implicit = _load('worker:codex\n')
    assert implicit.agents['worker'].env == {}
    assert implicit.agents['worker'].inherited_env_keys == ()
    assert policy.mode(implicit.agents['worker']) == 'always'
    # ...while a mode the config wrote, for the project or for the Agent, is handed over as chosen.
    project = _load('worker:codex\n\n[residency]\ndefault_mode = "auto"\n')
    assert project.agents['worker'].env == {ENV: 'auto'}
    assert project.agents['worker'].implicit_residency is False
    agent = _load(f'worker:codex\n\n[agents.worker.env]\n{ENV} = "auto"\n')
    assert agent.agents['worker'].env == {ENV: 'auto'}
    assert agent.agents['worker'].inherited_env_keys == ()


@linux_only
def test_history_keeps_an_ordinary_session_off_the_implicit_default(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[object, tuple[str, ...]]] = []
    monkeypatch.setattr(HISTORY, lambda root, agents: calls.append((root, frozenset(agents))) or ('worker',))

    config = _load('worker:codex, helper:claude\n')

    assert calls == [(None, {'worker', 'helper'})]
    assert config.residency_preserved == ('worker',)
    assert config.agents['worker'].env == {}
    assert config.agents['worker'].inherited_env_keys == ()
    assert policy.mode(config.agents['worker']) == 'always'
    assert config.agents['helper'].env == {ENV: 'auto'}
    # Never part of the record (the config signature) nor of the config text.
    assert 'residency_preserved' not in config.to_record()
    assert render_project_config_text(config) == 'worker:codex, helper:claude\n'

    replaced = replace(config, windows_explicit=True)
    assert replaced.residency_preserved == ('worker',)
    assert replaced.agents['worker'].env == {}
    assert replaced.agents['helper'].env == {ENV: 'auto'}
    # A rebuilt table never turns a preserved Agent into a worker either.
    ondemand = replace(config, residency=ResidencyConfig(default_mode='ondemand'))
    assert ondemand.agents['worker'].env == {}
    assert ondemand.agents['helper'].env == {ENV: 'ondemand'}


@linux_only
def test_history_is_only_consulted_for_a_table_without_a_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(HISTORY, lambda root, agents: calls.append(root) or ())

    for table in ('[residency]\ndefault_mode = "auto"\n', '[residency]\ndefault_mode = "always"\n'):
        config = _load(f'worker:codex\n\n{table}')
        assert calls == []
        assert config.residency_preserved == ()

    _load('worker:codex\n\n[residency]\nidle_s = 60\n')
    _load('worker:codex\n\n[residency]\n')
    assert calls == [None, None]


@linux_only
def test_empty_and_timing_only_tables_default_to_auto_and_render_implicit() -> None:
    empty = _load('worker:codex\n\n[residency]\n')
    assert empty.residency == ResidencyConfig(default_mode='auto')
    assert empty.residency.default_mode_explicit is False
    assert empty.residency.to_config_dict() == {}
    assert empty.agents['worker'].env == {ENV: 'auto'}
    assert empty.agents['worker'].implicit_residency is True
    # An empty table says nothing: it renders as no table and behaves the same.
    assert render_project_config_text(empty) == 'worker:codex\n'
    assert empty.to_record()['residency'] == ResidencyConfig().to_record()

    timing = _load('worker:codex\n\n[residency]\nidle_s = 60\n')
    assert timing.residency == ResidencyConfig(default_mode='auto', idle_s=60)
    assert timing.residency.default_mode_explicit is False
    assert timing.agents['worker'].env == {ENV: 'auto'}
    assert timing.agents['worker'].implicit_residency is True
    rendered = render_project_config_text(timing)
    assert rendered.startswith('worker:codex\n')
    assert '[residency]\nidle_s = 60\n' in rendered
    # The implicit mode stays implicit: a canonical render never pins it.
    assert 'default_mode' not in rendered
    assert 'min_resident_s' not in rendered
    assert 'probe_interval_s' not in rendered
    assert ENV not in rendered
    reloaded = _load(rendered)
    assert reloaded.residency == timing.residency
    assert reloaded.to_record() == timing.to_record()
    assert render_project_config_text(reloaded) == rendered

    # A later explicit choice replaces the carried mode and its provenance.
    ondemand = replace(timing, residency=ResidencyConfig(default_mode='ondemand'))
    assert ondemand.agents['worker'].env == {ENV: 'ondemand'}
    assert ondemand.agents['worker'].implicit_residency is False


@linux_only
def test_another_host_inherits_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, 'platform', 'darwin')

    for table in ('[residency]\ndefault_mode = "auto"\n', '[residency]\n', ''):
        config = _load(f'worker:codex\n\n{table}')
        assert all(ENV not in spec.env for spec in config.agents.values()), table
        assert all(spec.implicit_residency is False for spec in config.agents.values()), table
    assert _load('worker:codex\n\n[residency]\ndefault_mode = "auto"\n').residency is not None
    assert _load('worker:codex\n').residency is None


@pytest.mark.parametrize(
    ('overlay', 'message'),
    [
        ('[residency]\ndefault_mode = "sometimes"\n', 'residency.default_mode'),
        ('[residency]\ndefault_mode = 1\n', 'residency.default_mode'),
        ('[residency]\nidle_s = 0\n', 'residency.idle_s'),
        ('[residency]\nidle_s = 86401\n', 'residency.idle_s'),
        ('[residency]\nidle_s = 1800.0\n', 'residency.idle_s'),
        ('[residency]\nidle_s = true\n', 'residency.idle_s'),
        ('[residency]\nidle_s = "1800"\n', 'residency.idle_s'),
        ('[residency]\nmin_resident_s = -1\n', 'residency.min_resident_s'),
        ('[residency]\nmin_resident_s = 86401\n', 'residency.min_resident_s'),
        ('[residency]\nmin_resident_s = 600.0\n', 'residency.min_resident_s'),
        ('[residency]\nmin_resident_s = true\n', 'residency.min_resident_s'),
        ('[residency]\nmin_resident_s = "600"\n', 'residency.min_resident_s'),
        ('[residency]\nprobe_interval_s = 0\n', 'residency.probe_interval_s'),
        ('[residency]\nprobe_interval_s = 3601\n', 'residency.probe_interval_s'),
        ('[residency]\ntimeout_s = 1\n', 'unknown fields'),
        ('residency = "auto"\n', 'must be a table'),
    ],
)
def test_residency_values_are_validated_strictly(overlay: str, message: str) -> None:
    with pytest.raises(ConfigValidationError, match=message):
        _load(f'worker:codex\n\n{overlay}')


def test_threshold_bounds_are_inclusive() -> None:
    config = _load(
        'worker:codex\n\n[residency]\nidle_s = 86400\nmin_resident_s = 0\nprobe_interval_s = 3600\n'
    )

    # The retired minimum keeps its old inclusive range at the parser boundary, then leaves
    # no trace in the model.
    assert config.residency == ResidencyConfig(idle_s=86400, probe_interval_s=3600)
    assert config.residency.default_mode == 'auto'
    assert config.residency.to_config_dict() == {'idle_s': 86400, 'probe_interval_s': 3600}


@linux_only
def test_legacy_min_resident_key_alone_normalizes_to_absence() -> None:
    legacy = _load('worker:codex\n\n[residency]\nmin_resident_s = 600\n')

    # The retired minimum is not a timing value: a table that names only it is no table at
    # all, so the Agent takes the implicit auto exactly as if the section were absent.
    assert legacy.residency is None
    worker = legacy.agents['worker']
    assert worker.env == {ENV: 'auto'}
    assert worker.inherited_env_keys == (ENV,)
    assert worker.implicit_residency is True
    assert policy.mode(worker) == 'auto'
    assert 'residency' not in legacy.to_record()
    # Load never rewrites the file, and a canonical render drops the retired key.
    assert render_project_config_text(legacy) == 'worker:codex\n'
    assert _load(render_project_config_text(legacy)).to_record() == legacy.to_record()


@linux_only
def test_legacy_key_beside_explicit_timing_is_dropped_not_reinterpreted() -> None:
    both = _load('worker:codex\n\n[residency]\nidle_s = 60\nmin_resident_s = 600\nprobe_interval_s = 7\n')

    # The explicit idle_s decides the threshold; the legacy minimum is never summed,
    # maximized or reinterpreted as idle time.
    assert both.residency == ResidencyConfig(idle_s=60, probe_interval_s=7)
    assert both.residency.explicit_keys == ('idle_s', 'probe_interval_s')
    assert both.residency.to_config_dict() == {'idle_s': 60, 'probe_interval_s': 7}
    rendered = render_project_config_text(both)
    assert '[residency]\nidle_s = 60\nprobe_interval_s = 7\n' in rendered
    assert 'min_resident_s' not in rendered
    assert _load(rendered).residency == both.residency


@linux_only
def test_legacy_only_table_keeps_the_implicit_inheritance(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(HISTORY, lambda root, agents: ('worker',))

    legacy = _load('worker:codex, helper:claude\n\n[residency]\nmin_resident_s = 0\n')

    # Normalized absence preserves implicit mode and session inheritance.
    assert legacy.residency is None
    assert legacy.residency_preserved == ('worker',)
    assert legacy.agents['worker'].env == {}
    assert policy.mode(legacy.agents['worker']) == 'always'
    assert legacy.agents['helper'].env == {ENV: 'auto'}


def test_identity_ignores_the_retired_legacy_key() -> None:
    written = _load(
        'worker:codex\n\n[residency]\ndefault_mode = "auto"\nidle_s = 60\nmin_resident_s = 600\nprobe_interval_s = 7\n'
    )
    clean = _load('worker:codex\n\n[residency]\ndefault_mode = "auto"\nidle_s = 60\nprobe_interval_s = 7\n')
    legacy_only = _load('worker:codex\n\n[residency]\nmin_resident_s = 600\n')
    legacy_changed = _load('worker:codex\n\n[residency]\nmin_resident_s = 0\n')
    absent = _load('worker:codex\n')

    # Removing or changing the retired key alone: identical normalized identity, so no
    # residency restart or reload operation can follow from it.
    assert written.to_record() == clean.to_record()
    assert project_config_identity_payload(written) == project_config_identity_payload(clean)
    assert legacy_only.to_record() == legacy_changed.to_record() == absent.to_record()
    assert project_config_identity_payload(legacy_only) == project_config_identity_payload(absent)
    # A real timing change still moves the identity.
    assert project_config_identity_payload(clean) != project_config_identity_payload(absent)


@linux_only
def test_rendered_text_keeps_the_table_and_drops_the_inherited_key() -> None:
    config = _load(
        f'''worker:codex, pinned:codex

[residency]
default_mode = "auto"

[agents.pinned.env]
{ENV} = "always"
'''
    )
    assert config.agents['worker'].env == {ENV: 'auto'}

    text = render_project_config_text(config)

    # Only what the text wrote; the timing defaults are not pinned either.
    assert '[residency]\ndefault_mode = "auto"\n' in text
    assert 'idle_s' not in text
    assert text.count(ENV) == 1
    assert f'{ENV} = "always"' in text
    reloaded = _load(text)
    assert reloaded.to_record() == config.to_record()
    assert reloaded.agents['worker'].inherited_env_keys == (ENV,)
    assert render_project_config_text(reloaded) == text

    replaced = replace(config, windows_explicit=True)
    assert render_project_config_text(replaced).count(ENV) == 1
    assert replaced.agents['worker'].env == {ENV: 'auto'}


@linux_only
def test_windows_topology_renders_residency_without_inherited_env() -> None:
    text = 'version = 2\nentry_window = "main"\n\n[windows]\nmain = "worker:codex"\n\n[residency]\ndefault_mode = "ondemand"\n'
    config = _load(text)

    assert config.residency is not None
    assert config.agents['worker'].env == {ENV: 'ondemand'}
    rendered = render_project_config_text(config)
    assert '[residency]\ndefault_mode = "ondemand"\n' in rendered
    assert ENV not in rendered
    reloaded = _load(rendered)
    assert reloaded.residency == config.residency
    assert reloaded.agents['worker'].env == config.agents['worker'].env

    absent = 'version = 2\nentry_window = "main"\n\n[windows]\nmain = "worker:codex"\n'
    implicit = _load(absent)
    assert implicit.residency is None
    assert implicit.agents['worker'].env == {ENV: 'auto'}
    assert implicit.agents['worker'].implicit_residency is True
    implicit_rendered = render_project_config_text(implicit)
    assert '[residency]' not in implicit_rendered
    assert ENV not in implicit_rendered
    assert _load(implicit_rendered).agents['worker'].env == {ENV: 'auto'}


@linux_only
def test_compact_cmd_config_keeps_residency_as_an_overlay() -> None:
    config = _load('cmd; worker:codex\n\n[residency]\ndefault_mode = "auto"\n')

    assert config.cmd_enabled is True
    assert config.agents['worker'].env == {ENV: 'auto'}
    rendered = render_project_config_text(config)
    assert rendered.startswith('cmd; worker:codex\n')
    assert '[residency]' in rendered
    assert ENV not in rendered
    assert _load(rendered).to_record() == config.to_record()

    implicit = _load('cmd; worker:codex\n')
    assert implicit.residency is None
    assert implicit.agents['worker'].env == {ENV: 'auto'}
    assert render_project_config_text(implicit) == 'cmd; worker:codex\n'


@linux_only
def test_generated_agent_overlays_keep_residency(tmp_path: Path) -> None:
    config = _load('worker:codex\n\n[residency]\ndefault_mode = "auto"\n')
    _write_generated_agents(tmp_path)

    loop = apply_loop_capacity_overlays(config, tmp_path)
    result = apply_dynamic_agent_overlays(loop, tmp_path)

    assert result.residency == config.residency
    for name in ('worker', 'reviewer', 'coder'):
        assert result.agents[name].env == {ENV: 'auto'}, name
        assert policy.mode(result.agents[name]) == 'auto', name


@linux_only
@pytest.mark.parametrize('table', ['', '[residency]\nidle_s = 60\n\n'])
def test_generated_agents_do_not_take_the_implicit_default(tmp_path: Path, table: str) -> None:
    config = _load(f'worker:codex\n\n{table}')
    _write_generated_agents(tmp_path)

    loop = apply_loop_capacity_overlays(config, tmp_path)
    result = apply_dynamic_agent_overlays(loop, tmp_path)

    assert result.residency == config.residency
    # The configured Agent keeps the mode validation resolved for it; an Agent the overlay
    # generates from a record keeps the mode it runs under.
    assert result.agents['worker'].env == {ENV: 'auto'}
    assert result.agents['worker'].implicit_residency is True
    for name in ('reviewer', 'coder'):
        assert ENV not in result.agents[name].env, name
        assert policy.mode(result.agents[name]) == 'always', name
        assert result.agents[name].implicit_residency is False, name


@linux_only
def test_overlays_carry_the_preserved_agents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(HISTORY, lambda root, agents: ('worker',))
    config = _load('worker:codex, helper:claude\n')
    _write_generated_agents(tmp_path)

    loop = apply_loop_capacity_overlays(config, tmp_path)
    result = apply_dynamic_agent_overlays(loop, tmp_path)

    assert result.residency_preserved == ('worker',)
    assert result.agents['worker'].env == {}
    assert result.agents['helper'].env == {ENV: 'auto'}
    for name in ('reviewer', 'coder'):
        assert result.agents[name].env == {}, name


@linux_only
def test_spec_record_carries_the_effective_env() -> None:
    inherited = _load('worker:codex\n\n[residency]\ndefault_mode = "auto"\n').agents['worker']

    restored = _agent_spec_from_record(inherited.to_record())

    assert restored.env == {ENV: 'auto'}
    assert policy.mode(restored) == 'auto'
    assert restored == inherited
    assert 'implicit_residency' not in inherited.to_record()


@linux_only
def test_rebuilding_with_another_residency_drops_the_stale_inherited_mode() -> None:
    auto = _load(
        f'''worker:codex, pinned:codex

[residency]
default_mode = "auto"

[agents.worker.env]
FOO = "bar"

[agents.pinned.env]
{ENV} = "always"
'''
    )
    assert auto.agents['worker'].env == {'FOO': 'bar', ENV: 'auto'}

    ondemand = replace(auto, residency=ResidencyConfig(default_mode='ondemand'))
    assert ondemand.agents['worker'].env == {'FOO': 'bar', ENV: 'ondemand'}
    assert policy.mode(ondemand.agents['worker']) == 'ondemand'
    assert ondemand.agents['worker'].implicit_residency is False

    always = replace(auto, residency=ResidencyConfig(default_mode='always'))
    assert always.agents['worker'].env == {'FOO': 'bar'}
    assert always.agents['worker'].inherited_env_keys == ()
    worker_overlay = render_project_config_text(always).split('[agents.pinned.env]')[0]
    assert f'[agents.worker.env]\nFOO = "bar"\n' in worker_overlay
    assert ENV not in worker_overlay

    # Without a table the implicit default applies: a stale inherited mode goes, auto stays.
    off = replace(ondemand, residency=None)
    assert off.residency is None
    assert off.agents['worker'].env == {'FOO': 'bar', ENV: 'auto'}
    assert off.agents['worker'].inherited_env_keys == (ENV,)

    # A rebuild never touches an Agent's own value.
    assert ondemand.agents['pinned'].env == {ENV: 'always'}
    assert off.agents['pinned'].env == {ENV: 'always'}
