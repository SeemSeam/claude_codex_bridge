from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from resource_usage.global_roots import (
    GLOBAL_ROOT_ERROR_CODES,
    GLOBAL_ROOT_KEYS,
    discover_global_roots,
)

pytestmark = pytest.mark.skipif(
    os.name == 'nt' or not hasattr(os, 'symlink'),
    reason='POSIX global root layout and symlink component checks',
)

_SAFE_KEY_RE = re.compile(r'^[a-z][a-z0-9_]{0,79}$')
_SENTINEL_TOKEN = 'SECRET-SENTINEL-DO-NOT-LEAK'
_PROJECT_ID_HEX = 'a' * 64


@pytest.fixture(autouse=True)
def _isolated_global_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    home = tmp_path.resolve() / 'home'
    home.mkdir(parents=True, exist_ok=True)
    for var in (
        'XDG_CACHE_HOME',
        'XDG_DATA_HOME',
        'XDG_STATE_HOME',
        'CODEX_INSTALL_PREFIX',
        'CCB_RUN_DIR',
        'CCB_INSTALL_DIR',
        'CCB_NPM_PACKAGE_ROOT',
        'CCB_SOURCE_HOME',
        'LOCALAPPDATA',
        'APPDATA',
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('USERPROFILE', str(home))
    return home


def _make_install(
    root: Path,
    *,
    version: str = '8.7.0',
    build_info: dict[str, object] | None = None,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / 'lib').mkdir(exist_ok=True)
    (root / 'ccb.py').write_text('#!/usr/bin/env python3\n', encoding='utf-8')
    (root / 'VERSION').write_text(f'{version}\n', encoding='utf-8')
    payload: dict[str, object] = (
        dict(build_info)
        if build_info is not None
        else {
            'version': version,
            'commit': 'abc1234',
            'channel': 'stable',
            'source_kind': 'release',
            'install_mode': 'release',
        }
    )
    (root / 'BUILD_INFO.json').write_text(json.dumps(payload), encoding='utf-8')
    return root


def _make_user_provider_cache(cache_dir: Path, provider: str = 'gemini') -> Path:
    manifest = cache_dir / 'provider-cache' / provider / 'MANIFEST.json'
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        json.dumps(
            {
                'schema_version': 1,
                'record_type': 'ccb_user_provider_cache_manifest',
                'provider': provider,
                'scope': 'user',
                'entries': [],
            }
        ),
        encoding='utf-8',
    )
    return cache_dir


def _tree_snapshot(root: Path) -> list[tuple[object, ...]]:
    rows: list[tuple[object, ...]] = []
    for current, dirnames, filenames in os.walk(root, followlinks=False):
        current_path = Path(current)
        for name in (*dirnames, *filenames):
            entry = current_path / name
            st = entry.lstat()
            rows.append(
                (
                    entry.relative_to(root).as_posix(),
                    st.st_mode,
                    st.st_size,
                    st.st_mtime_ns,
                    st.st_ino,
                )
            )
    return sorted(rows)


def _assert_sanitized_contract(
    roots: dict[str, Path],
    errors: dict[str, int],
) -> None:
    for key, path in roots.items():
        assert key in GLOBAL_ROOT_KEYS
        assert key != 'shared'
        assert _SAFE_KEY_RE.fullmatch(key)
        assert isinstance(path, Path)
        assert path.is_absolute()
        assert '..' not in path.parts
        assert _SENTINEL_TOKEN not in key
    for reason, count in errors.items():
        assert reason in GLOBAL_ROOT_ERROR_CODES
        assert _SAFE_KEY_RE.fullmatch(reason)
        assert isinstance(count, int) and not isinstance(count, bool) and count > 0
        assert _SENTINEL_TOKEN not in reason


def test_discovers_confirmed_installs_and_cache_ignoring_backups_and_other_projects(
    _isolated_global_env: Path,
) -> None:
    home = _isolated_global_env
    ccb3 = _make_install(home / '.local' / 'share' / 'ccb3' / 'app', version='9.0.0')
    ccb2 = _make_install(home / '.local' / 'share' / 'ccb2' / 'app', version='8.6.11')
    codex_dual = _make_install(home / '.local' / 'share' / 'codex-dual', version='8.7.0')
    cache = _make_user_provider_cache(home / '.cache' / 'ccb')

    # Sibling backups, tools, other projects, and state dirs must never be claimed.
    _make_install(home / '.local' / 'share' / 'ccb3-backup' / 'app')
    _make_install(home / '.local' / 'share' / 'codex-dual.bak')
    (home / '.local' / 'share' / 'ccb-maintenance-backups' / 'snap').mkdir(parents=True)
    (home / '.local' / 'share' / 'ccb' / 'tools' / 'workbench').mkdir(parents=True)
    _make_user_provider_cache(home / '.cache' / 'ccb.bak')
    (home / '.local' / 'state' / 'ccb' / 'projects' / _PROJECT_ID_HEX).mkdir(parents=True)
    (home / 'other-project' / '.ccb').mkdir(parents=True)

    before = _tree_snapshot(home)
    roots, errors = discover_global_roots()
    after = _tree_snapshot(home)

    _assert_sanitized_contract(roots, errors)
    assert errors == {}
    assert roots == {
        'install_ccb3': ccb3,
        'install_ccb2': ccb2,
        'install_codex_dual': codex_dual,
        'ccb_xdg_cache': cache,
    }
    assert after == before


def test_partial_install_presence_does_not_emit_false_missing_errors(
    _isolated_global_env: Path,
) -> None:
    home = _isolated_global_env
    ccb3 = _make_install(home / '.local' / 'share' / 'ccb3' / 'app')

    roots, errors = discover_global_roots()

    _assert_sanitized_contract(roots, errors)
    assert roots == {'install_ccb3': ccb3}
    assert errors == {}


@pytest.mark.parametrize(
    'marker_kind',
    [
        'user_provider_manifest_gemini',
        'user_provider_manifest_pi',
        'role_catalog_with_role_toml',
        'legacy_projects_manifest_16hex',
        'tmux_git_cache',
        'legacy_daemon_json',
    ],
)
def test_confirms_known_ccb_xdg_cache_markers(
    _isolated_global_env: Path,
    marker_kind: str,
) -> None:
    home = _isolated_global_env
    cache_dir = home / '.cache' / 'ccb'
    if marker_kind == 'user_provider_manifest_gemini':
        _make_user_provider_cache(cache_dir, provider='gemini')
    elif marker_kind == 'user_provider_manifest_pi':
        _make_user_provider_cache(cache_dir, provider='pi')
    elif marker_kind == 'role_catalog_with_role_toml':
        role_toml = cache_dir / 'role-catalogs' / 'agent-roles-spec' / 'roles' / 'worker' / 'role.toml'
        role_toml.parent.mkdir(parents=True)
        role_toml.write_text('id = "worker"\n', encoding='utf-8')
    elif marker_kind == 'legacy_projects_manifest_16hex':
        bucket = _PROJECT_ID_HEX[:16]
        manifest = cache_dir / 'projects' / bucket / 'provider-cache' / 'claude' / 'MANIFEST.json'
        manifest.parent.mkdir(parents=True)
        manifest.write_text(
            json.dumps(
                {
                    'schema_version': 1,
                    'record_type': 'ccb_external_provider_cache_manifest',
                    'provider': 'claude',
                    'project_id': _PROJECT_ID_HEX,
                }
            ),
            encoding='utf-8',
        )
    elif marker_kind == 'tmux_git_cache':
        cache_dir.mkdir(parents=True)
        (cache_dir / 'tmux-git-987654.cache').write_text('1700000000\nmain\n', encoding='utf-8')
    elif marker_kind == 'legacy_daemon_json':
        cache_dir.mkdir(parents=True)
        (cache_dir / 'caskd.json').write_text('{"pid": 12345}\n', encoding='utf-8')

    roots, errors = discover_global_roots()

    _assert_sanitized_contract(roots, errors)
    assert roots == {'ccb_xdg_cache': cache_dir}
    assert errors == {}


@pytest.mark.parametrize(
    'case',
    [
        'empty_dir',
        'unknown_files',
        'generic_gemini_npm_xdg_dirs_only',
        'generic_claude_versions_dir_only',
        'generic_empty_role_catalog_dir',
        'generic_empty_tools_workbench_dir',
        'corrupt_gemini_manifest_even_with_npm_xdg_dirs',
        'corrupt_pi_manifest_even_with_valid_gemini_manifest',
        'corrupt_legacy_with_valid_user_manifest',
        'empty_role_file',
        'wrong_manifest_record_type',
        'empty_legacy_daemon_json',
        'invalid_tmux_git_cache_format',
        'contains_git',
        'contains_ccb_anchor',
        'contains_build_info',
    ],
)
def test_rejects_unknown_generic_or_corrupt_cache_directory(
    _isolated_global_env: Path,
    case: str,
) -> None:
    home = _isolated_global_env
    cache_dir = home / '.cache' / 'ccb'
    cache_dir.mkdir(parents=True)
    if case == 'unknown_files':
        (cache_dir / 'unrelated.db').write_text('not ccb', encoding='utf-8')
    elif case == 'generic_gemini_npm_xdg_dirs_only':
        (cache_dir / 'provider-cache' / 'gemini' / 'npm').mkdir(parents=True)
        (cache_dir / 'provider-cache' / 'gemini' / 'xdg').mkdir(parents=True)
    elif case == 'generic_claude_versions_dir_only':
        (cache_dir / 'provider-cache' / 'claude' / 'versions').mkdir(parents=True)
    elif case == 'generic_empty_role_catalog_dir':
        (cache_dir / 'role-catalogs' / 'agent-roles-spec' / 'roles').mkdir(parents=True)
    elif case == 'generic_empty_tools_workbench_dir':
        (cache_dir / 'tools' / 'workbench').mkdir(parents=True)
    elif case == 'corrupt_gemini_manifest_even_with_npm_xdg_dirs':
        gemini_dir = cache_dir / 'provider-cache' / 'gemini'
        (gemini_dir / 'npm').mkdir(parents=True)
        (gemini_dir / 'xdg').mkdir(parents=True)
        (gemini_dir / 'MANIFEST.json').write_text('{corrupt-json', encoding='utf-8')
    elif case == 'corrupt_pi_manifest_even_with_valid_gemini_manifest':
        _make_user_provider_cache(cache_dir, provider='gemini')
        pi_dir = cache_dir / 'provider-cache' / 'pi'
        pi_dir.mkdir(parents=True)
        (pi_dir / 'MANIFEST.json').write_text('{corrupt-json', encoding='utf-8')
    elif case == 'corrupt_legacy_with_valid_user_manifest':
        _make_user_provider_cache(cache_dir)
        legacy = cache_dir / 'projects' / _PROJECT_ID_HEX[:16] / 'provider-cache' / 'claude'
        legacy.mkdir(parents=True)
        (legacy / 'MANIFEST.json').write_text('{', encoding='utf-8')
    elif case == 'empty_role_file':
        role = cache_dir / 'role-catalogs' / 'agent-roles-spec' / 'roles' / 'worker'
        role.mkdir(parents=True)
        (role / 'role.toml').touch()
    elif case == 'wrong_manifest_record_type':
        manifest = cache_dir / 'provider-cache' / 'gemini' / 'MANIFEST.json'
        manifest.parent.mkdir(parents=True)
        manifest.write_text(
            json.dumps({'schema_version': 1, 'record_type': 'other_app', 'provider': 'gemini', 'scope': 'user'}),
            encoding='utf-8',
        )
    elif case == 'empty_legacy_daemon_json':
        (cache_dir / 'caskd.json').write_text('{}\n', encoding='utf-8')
    elif case == 'invalid_tmux_git_cache_format':
        (cache_dir / 'tmux-git-123.cache').write_text('not-a-timestamp\nmain\n', encoding='utf-8')
    elif case == 'contains_git':
        _make_user_provider_cache(cache_dir)
        (cache_dir / '.git').mkdir()
    elif case == 'contains_ccb_anchor':
        _make_user_provider_cache(cache_dir)
        (cache_dir / '.ccb').mkdir()
    elif case == 'contains_build_info':
        _make_user_provider_cache(cache_dir)
        (cache_dir / 'BUILD_INFO.json').write_text('{}', encoding='utf-8')

    roots, errors = discover_global_roots()

    _assert_sanitized_contract(roots, errors)
    assert roots == {}
    assert errors == {'cache_unverified': 1}

def test_cache_marker_cannot_authorize_inventory_of_home(tmp_path: Path) -> None:
    base = tmp_path.resolve()
    home = _make_user_provider_cache(base / 'ccb')
    roots, errors = discover_global_roots(home=home, env={'XDG_CACHE_HOME': str(base)})
    assert not roots and errors == {'xdg_cache_home_untrusted': 1}


def test_respects_isolated_xdg_cache_home_without_falling_back_to_home_cache(
    _isolated_global_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    home = _isolated_global_env
    _make_user_provider_cache(home / '.cache' / 'ccb')
    isolated_xdg = tmp_path.resolve() / 'isolated-xdg-cache'
    custom_cache = _make_user_provider_cache(isolated_xdg / 'ccb')
    monkeypatch.setenv('XDG_CACHE_HOME', str(isolated_xdg))

    roots, errors = discover_global_roots()

    _assert_sanitized_contract(roots, errors)
    assert roots == {'ccb_xdg_cache': custom_cache}
    assert errors == {}


@pytest.mark.parametrize(
    'source_kind',
    ['git_dir', 'git_file', 'parent_git_dir', 'install_mode_source', 'source_kind_source'],
)
def test_rejects_source_checkout_as_installation(
    _isolated_global_env: Path,
    source_kind: str,
) -> None:
    home = _isolated_global_env
    if source_kind == 'parent_git_dir':
        install = _make_install(home / '.local' / 'share' / 'ccb3' / 'app')
        (install.parent / '.git').mkdir()
    elif source_kind == 'git_dir':
        install = _make_install(home / '.local' / 'share' / 'codex-dual')
        (install / '.git').mkdir()
    elif source_kind == 'git_file':
        install = _make_install(home / '.local' / 'share' / 'codex-dual')
        (install / '.git').write_text('gitdir: /tmp/worktree\n', encoding='utf-8')
    elif source_kind == 'install_mode_source':
        _make_install(
            home / '.local' / 'share' / 'codex-dual',
            build_info={'version': '8.7.0', 'install_mode': 'source', 'source_kind': 'source'},
        )
    elif source_kind == 'source_kind_source':
        _make_install(
            home / '.local' / 'share' / 'codex-dual',
            build_info={'version': '8.7.0', 'source_kind': 'source'},
        )

    roots, errors = discover_global_roots()

    _assert_sanitized_contract(roots, errors)
    assert roots == {}
    assert errors == {'install_source_checkout': 1}


@pytest.mark.parametrize(
    'broken_case,expected_error',
    [
        ('missing_build_info', 'install_unverified'),
        ('corrupt_build_info', 'install_unverified'),
        ('missing_version', 'install_unverified'),
        ('version_mismatch', 'install_unverified'),
        ('missing_ccb_py', 'install_unverified'),
        ('lib_is_file', 'install_unverified'),
        ('has_ccb_project_anchor', 'install_unverified'),
        ('slot_is_file', 'install_not_directory'),
    ],
)
def test_rejects_unverified_or_non_directory_install_slot(
    _isolated_global_env: Path,
    broken_case: str,
    expected_error: str,
) -> None:
    home = _isolated_global_env
    slot = home / '.local' / 'share' / 'codex-dual'
    if broken_case == 'slot_is_file':
        slot.parent.mkdir(parents=True, exist_ok=True)
        slot.write_text('not a directory', encoding='utf-8')
    else:
        _make_install(slot)
        if broken_case == 'missing_build_info':
            (slot / 'BUILD_INFO.json').unlink()
        elif broken_case == 'corrupt_build_info':
            (slot / 'BUILD_INFO.json').write_text('{not-json', encoding='utf-8')
        elif broken_case == 'missing_version':
            (slot / 'VERSION').unlink()
        elif broken_case == 'version_mismatch':
            (slot / 'VERSION').write_text('9.9.9\n', encoding='utf-8')
        elif broken_case == 'missing_ccb_py':
            (slot / 'ccb.py').unlink()
        elif broken_case == 'lib_is_file':
            (slot / 'lib').rmdir()
            (slot / 'lib').write_text('not a dir', encoding='utf-8')
        elif broken_case == 'has_ccb_project_anchor':
            (slot / '.ccb').mkdir()

    roots, errors = discover_global_roots()

    _assert_sanitized_contract(roots, errors)
    assert roots == {}
    assert errors == {expected_error: 1}


def test_arbitrary_env_paths_are_not_treated_as_authorization(
    _isolated_global_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    home = _isolated_global_env
    external = tmp_path.resolve() / f'external-{_SENTINEL_TOKEN}'
    external_install = _make_install(external / 'custom-install')
    external_data = _make_install(external / 'xdg-data' / 'codex-dual')
    external_run = _make_user_provider_cache(external / 'custom-run')
    unverified_xdg = external / 'xdg-cache'
    (unverified_xdg / 'ccb').mkdir(parents=True)
    (unverified_xdg / 'ccb' / 'random.txt').write_text('not ccb', encoding='utf-8')

    monkeypatch.setenv('CODEX_INSTALL_PREFIX', str(external_install))
    monkeypatch.setenv('XDG_DATA_HOME', str(external_data.parent))
    monkeypatch.setenv('CCB_RUN_DIR', str(external_run))
    monkeypatch.setenv('XDG_CACHE_HOME', str(unverified_xdg))

    roots, errors = discover_global_roots()

    _assert_sanitized_contract(roots, errors)
    assert roots == {}
    assert errors == {
        'cache_unverified': 1,
        'untrusted_install_prefix_env': 1,
        'untrusted_run_dir_env': 1,
    }
    assert home.exists()


def test_matching_standard_override_envs_do_not_error(
    _isolated_global_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = _isolated_global_env
    codex_dual = _make_install(home / '.local' / 'share' / 'codex-dual')
    cache = _make_user_provider_cache(home / '.cache' / 'ccb')
    monkeypatch.setenv('CODEX_INSTALL_PREFIX', str(codex_dual))
    monkeypatch.setenv('CCB_RUN_DIR', str(cache))

    roots, errors = discover_global_roots()

    _assert_sanitized_contract(roots, errors)
    assert roots == {'install_codex_dual': codex_dual, 'ccb_xdg_cache': cache}
    assert errors == {}


@pytest.mark.parametrize(
    'bad_xdg,expected_error',
    [
        ('relative/cache', 'xdg_cache_home_invalid'),
        ('/tmp/../etc', 'xdg_cache_home_invalid'),
        ('/', 'xdg_cache_home_untrusted'),
        ('/tmp/proj/.ccb/agents/codex/provider-state/codex/home', 'xdg_cache_home_untrusted'),
        ('/tmp/cache/ccb/provider-cache/gemini/xdg', 'xdg_cache_home_untrusted'),
        ('/tmp/cache/ccb/provider-cache/pi/xdg', 'xdg_cache_home_untrusted'),
    ],
)
def test_rejects_invalid_or_untrusted_xdg_cache_home(
    _isolated_global_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_xdg: str,
    expected_error: str,
) -> None:
    monkeypatch.setenv('XDG_CACHE_HOME', bad_xdg)

    roots, errors = discover_global_roots()

    _assert_sanitized_contract(roots, errors)
    assert roots == {}
    assert errors == {expected_error: 1}


@pytest.mark.parametrize(
    'symlink_target,expected_error',
    [
        ('home', 'home_via_symlink'),
        ('dot_local', 'install_via_symlink'),
        ('share', 'install_via_symlink'),
        ('ccb3_parent', 'install_via_symlink'),
        ('ccb3_app', 'install_via_symlink'),
        ('marker_build_info', 'install_via_symlink'),
        ('marker_ccb_py', 'install_via_symlink'),
        ('marker_lib', 'install_via_symlink'),
        ('dot_cache', 'cache_via_symlink'),
        ('cache_ccb', 'cache_via_symlink'),
        ('cache_marker_only', 'cache_via_symlink'),
    ],
)
def test_rejects_symlink_components_and_symlinked_markers(
    _isolated_global_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    symlink_target: str,
    expected_error: str,
) -> None:
    home = _isolated_global_env
    outside = tmp_path.resolve() / 'outside'
    outside.mkdir()

    if symlink_target == 'home':
        real_home = outside / 'real-home'
        _make_install(real_home / '.local' / 'share' / 'codex-dual')
        link_home = tmp_path.resolve() / 'link-home'
        link_home.symlink_to(real_home, target_is_directory=True)
        monkeypatch.setenv('HOME', str(link_home))
    elif symlink_target == 'dot_local':
        real_local = outside / 'real-local'
        _make_install(real_local / 'share' / 'codex-dual')
        (home / '.local').symlink_to(real_local, target_is_directory=True)
    elif symlink_target == 'share':
        real_share = outside / 'real-share'
        _make_install(real_share / 'codex-dual')
        (home / '.local').mkdir(parents=True)
        (home / '.local' / 'share').symlink_to(real_share, target_is_directory=True)
    elif symlink_target == 'ccb3_parent':
        real_ccb3 = outside / 'real-ccb3'
        _make_install(real_ccb3 / 'app')
        (home / '.local' / 'share').mkdir(parents=True)
        (home / '.local' / 'share' / 'ccb3').symlink_to(real_ccb3, target_is_directory=True)
    elif symlink_target == 'ccb3_app':
        real_app = _make_install(outside / 'real-app')
        (home / '.local' / 'share' / 'ccb3').mkdir(parents=True)
        (home / '.local' / 'share' / 'ccb3' / 'app').symlink_to(real_app, target_is_directory=True)
    elif symlink_target == 'marker_build_info':
        slot = _make_install(home / '.local' / 'share' / 'codex-dual')
        target = outside / 'BUILD_INFO.json'
        target.write_text((slot / 'BUILD_INFO.json').read_text(encoding='utf-8'), encoding='utf-8')
        (slot / 'BUILD_INFO.json').unlink()
        (slot / 'BUILD_INFO.json').symlink_to(target)
    elif symlink_target == 'marker_ccb_py':
        slot = _make_install(home / '.local' / 'share' / 'codex-dual')
        target = outside / 'ccb.py'
        target.write_text('#!/usr/bin/env python3\n', encoding='utf-8')
        (slot / 'ccb.py').unlink()
        (slot / 'ccb.py').symlink_to(target)
    elif symlink_target == 'marker_lib':
        slot = _make_install(home / '.local' / 'share' / 'codex-dual')
        target = outside / 'lib'
        target.mkdir()
        (slot / 'lib').rmdir()
        (slot / 'lib').symlink_to(target, target_is_directory=True)
    elif symlink_target == 'dot_cache':
        real_cache = outside / 'real-cache'
        _make_user_provider_cache(real_cache / 'ccb')
        (home / '.cache').symlink_to(real_cache, target_is_directory=True)
    elif symlink_target == 'cache_ccb':
        real_ccb_cache = _make_user_provider_cache(outside / 'real-ccb-cache')
        (home / '.cache').mkdir(parents=True)
        (home / '.cache' / 'ccb').symlink_to(real_ccb_cache, target_is_directory=True)
    elif symlink_target == 'cache_marker_only':
        real_provider = outside / 'provider-cache'
        _make_user_provider_cache(outside)
        cache_dir = home / '.cache' / 'ccb'
        cache_dir.mkdir(parents=True)
        (cache_dir / 'provider-cache').symlink_to(real_provider, target_is_directory=True)

    roots, errors = discover_global_roots()

    _assert_sanitized_contract(roots, errors)
    assert roots == {}
    assert errors == {expected_error: 1}


@pytest.mark.parametrize(
    'home_case,expected_error',
    [
        ('empty_home_no_roots', 'global_roots_missing'),
        ('unset_home', 'home_unknown'),
        ('relative_home', 'home_invalid'),
        ('managed_provider_home', 'home_invalid'),
        ('missing_home', 'home_missing'),
        ('file_home', 'home_not_directory'),
    ],
)
def test_reports_missing_or_unknown_reasons_without_real_home_fallback(
    _isolated_global_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    home_case: str,
    expected_error: str,
) -> None:
    if home_case == 'unset_home':
        monkeypatch.delenv('HOME', raising=False)
        monkeypatch.delenv('USERPROFILE', raising=False)
    elif home_case == 'relative_home':
        monkeypatch.setenv('HOME', 'relative/home')
    elif home_case == 'managed_provider_home':
        managed = tmp_path.resolve() / 'proj' / '.ccb' / 'agents' / 'codex' / 'provider-state' / 'codex' / 'home'
        managed.mkdir(parents=True)
        monkeypatch.setenv('HOME', str(managed))
    elif home_case == 'missing_home':
        monkeypatch.setenv('HOME', str(tmp_path.resolve() / f'missing-{_SENTINEL_TOKEN}'))
    elif home_case == 'file_home':
        file_home = tmp_path.resolve() / 'home-file'
        file_home.write_text('not a dir', encoding='utf-8')
        monkeypatch.setenv('HOME', str(file_home))

    roots, errors = discover_global_roots()

    _assert_sanitized_contract(roots, errors)
    assert roots == {}
    assert errors == {expected_error: 1}


@pytest.mark.skipif(
    not hasattr(os, 'geteuid') or os.geteuid() == 0,
    reason='chmod permission denial requires non-root POSIX user',
)
def test_reports_permission_denied_on_unreadable_candidate_dir(
    _isolated_global_env: Path,
) -> None:
    home = _isolated_global_env
    install = _make_install(home / '.local' / 'share' / 'codex-dual')
    cache = _make_user_provider_cache(home / '.cache' / 'ccb')
    install.chmod(0o000)
    cache.chmod(0o000)
    try:
        roots, errors = discover_global_roots()
    finally:
        install.chmod(0o755)
        cache.chmod(0o755)

    _assert_sanitized_contract(roots, errors)
    assert roots == {}
    assert errors == {
        'cache_permission_denied': 1,
        'install_permission_denied': 1,
    }


@pytest.mark.parametrize(
    'marker_case,expected_error',
    [
        ('install_build_info', 'install_unverified'),
        ('install_version', 'install_unverified'),
        ('install_ccb_py', 'install_unverified'),
        ('cache_pi_manifest', 'cache_unverified'),
        ('cache_daemon_json', 'cache_unverified'),
        ('cache_tmux_git', 'cache_unverified'),
    ],
)
def test_rejects_multi_link_marker_files_before_any_reads(
    _isolated_global_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    marker_case: str,
    expected_error: str,
) -> None:
    home = _isolated_global_env
    outside = tmp_path.resolve() / 'hardlink-sink'
    outside.mkdir()

    if marker_case.startswith('install_'):
        slot = _make_install(home / '.local' / 'share' / 'codex-dual')
        name = {
            'install_build_info': 'BUILD_INFO.json',
            'install_version': 'VERSION',
            'install_ccb_py': 'ccb.py',
        }[marker_case]
        marker_path = slot / name
    elif marker_case == 'cache_pi_manifest':
        cache_dir = _make_user_provider_cache(home / '.cache' / 'ccb', provider='pi')
        marker_path = cache_dir / 'provider-cache' / 'pi' / 'MANIFEST.json'
    elif marker_case == 'cache_daemon_json':
        cache_dir = home / '.cache' / 'ccb'
        cache_dir.mkdir(parents=True)
        marker_path = cache_dir / 'caskd.json'
        marker_path.write_text('{"pid": 12345}\n', encoding='utf-8')
    else:
        cache_dir = home / '.cache' / 'ccb'
        cache_dir.mkdir(parents=True)
        marker_path = cache_dir / 'tmux-git-42.cache'
        marker_path.write_text('1700000000\nmain\n', encoding='utf-8')

    os.link(marker_path, outside / 'extra-link')

    real_open = os.open
    opened_paths: list[Path] = []

    def _spy_open(path: object, *args: object, **kwargs: object) -> int:
        opened_paths.append(Path(os.fspath(path)))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, 'open', _spy_open)

    roots, errors = discover_global_roots()

    _assert_sanitized_contract(roots, errors)
    assert roots == {}
    assert errors == {expected_error: 1}
    assert marker_path not in opened_paths
