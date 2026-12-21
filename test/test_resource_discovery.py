from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import socket
import tempfile

import pytest

import process_liveness
from project.discovery import WORKSPACE_BINDING_FILENAME
from project.identity_store import (
    PROJECT_IDENTITY_FILENAME,
    PROJECT_IDENTITY_LOCK_FILENAME,
    PROJECT_IDENTITY_RECORD_TYPE,
    PROJECT_IDENTITY_SCHEMA_VERSION,
)
from project.ids import compute_legacy_project_id
from resource_usage import DISCOVERY_ERROR_CODES, ResourceProject, resolve_project
import storage.path_helpers as path_helpers


_PROJECT_ID_A = 'a' * 64
_PROJECT_ID_B = 'b' * 64


@pytest.fixture(autouse=True)
def _clean_runtime_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in (
        'CCB_RUNTIME_STATE_HOME',
        'XDG_STATE_HOME',
        'WSL_INTEROP',
        'WSL_DISTRO_NAME',
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(path_helpers, 'is_wsl', lambda: False)
    monkeypatch.setattr(path_helpers, '_account_home_dir', lambda: tmp_path / '.account-home')


def _write_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding='utf-8')


def _write_identity(
    project_root: Path,
    *,
    project_id: str = _PROJECT_ID_A,
    bound_root: Path | str | None = None,
    project_slug: str = 'demo-aaaaaaaa',
) -> Path:
    resolved_bound = str(bound_root if bound_root is not None else project_root.resolve())
    path = project_root / '.ccb' / PROJECT_IDENTITY_FILENAME
    _write_json(
        path,
        {
            'schema_version': PROJECT_IDENTITY_SCHEMA_VERSION,
            'record_type': PROJECT_IDENTITY_RECORD_TYPE,
            'project_id': project_id,
            'project_slug': project_slug,
            'created_at': '2026-12-01T00:00:00Z',
            'bound_root': resolved_bound,
            'binding_epoch': 1,
            'identity_origin': 'new-random',
            'last_bound_at': '2026-12-01T00:00:00Z',
            'legacy_project_ids': [],
        },
    )
    return path


def _write_runtime_ref(
    ccb_dir: Path,
    *,
    project_id: str,
    runtime_root: Path | str,
) -> Path:
    path = ccb_dir / path_helpers.RUNTIME_ROOT_REF_FILENAME
    _write_json(
        path,
        {
            'schema_version': 1,
            'record_type': path_helpers.RUNTIME_ROOT_REF_RECORD_TYPE,
            'project_id': project_id,
            'runtime_state_root': str(runtime_root),
            'created_at': '2026-12-01T00:00:00Z',
        },
    )
    return path


def _write_runtime_marker(
    runtime_root: Path,
    *,
    project_id: str,
    project_root: Path | str,
    anchor_path: Path | str | None = None,
    runtime_root_path: Path | str | None = None,
) -> Path:
    resolved_project = Path(project_root)
    path = runtime_root / path_helpers.RUNTIME_ROOT_MARKER_FILENAME
    _write_json(
        path,
        {
            'schema_version': 1,
            'record_type': path_helpers.RUNTIME_ROOT_RECORD_TYPE,
            'project_id': project_id,
            'project_root': str(resolved_project),
            'anchor_path': str(anchor_path if anchor_path is not None else resolved_project / '.ccb'),
            'runtime_root_path': str(runtime_root_path if runtime_root_path is not None else runtime_root),
            'created_at': '2026-12-01T00:00:00Z',
        },
    )
    return path


def _tree_snapshot(root: Path) -> dict[str, tuple[str, int, str]]:
    snapshot: dict[str, tuple[str, int, str]] = {}
    for entry in sorted(root.rglob('*')):
        rel = entry.relative_to(root).as_posix()
        if entry.is_symlink():
            snapshot[rel] = ('symlink', 0, '')
        elif entry.is_dir():
            snapshot[rel] = ('dir', 0, '')
        elif entry.is_file():
            data = entry.read_bytes()
            snapshot[rel] = ('file', len(data), hashlib.sha256(data).hexdigest())
    return snapshot


def test_discovery_order_explicit_workspace_binding_and_nearest_anchor(tmp_path: Path) -> None:
    anchor_proj = tmp_path / 'anchor-proj'
    nested = anchor_proj / 'src' / 'pkg'
    nested.mkdir(parents=True)
    (anchor_proj / '.ccb').mkdir()
    _write_identity(anchor_proj, project_id=_PROJECT_ID_A)

    target_proj = tmp_path / 'target-proj'
    (target_proj / '.ccb').mkdir(parents=True)
    _write_identity(target_proj, project_id=_PROJECT_ID_B, project_slug='target-bbbbbbbb')

    explicit_proj = tmp_path / 'explicit-proj'
    (explicit_proj / '.ccb').mkdir(parents=True)
    _write_identity(explicit_proj, project_id='c' * 64, project_slug='explicit-cccccccc')

    # 1. Nearest anchor from subdirectory.
    resolved_anchor = resolve_project(nested)
    assert isinstance(resolved_anchor, ResourceProject)
    assert resolved_anchor.project_root == anchor_proj.resolve()
    assert resolved_anchor.ccb_dir == (anchor_proj / '.ccb').resolve()
    assert resolved_anchor.roots == (('project', (anchor_proj / '.ccb').resolve()),)
    assert resolved_anchor.source == 'anchor'
    assert resolved_anchor.identity_status == 'ok'
    assert resolved_anchor.runtime_status == 'in_project'
    assert resolved_anchor.project_id == _PROJECT_ID_A
    assert resolved_anchor.project_slug == 'demo-aaaaaaaa'
    assert resolved_anchor.errors_by_reason == {}
    assert resolved_anchor.trusted is True

    # 2. Workspace binding overrides ancestor .ccb anchor.
    workspace_dir = anchor_proj / 'worktree' / 'sub'
    workspace_dir.mkdir(parents=True)
    _write_json(
        anchor_proj / 'worktree' / WORKSPACE_BINDING_FILENAME,
        {'target_project': str(target_proj)},
    )
    resolved_binding = resolve_project(workspace_dir)
    assert resolved_binding.project_root == target_proj.resolve()
    assert resolved_binding.source == 'workspace-binding'
    assert resolved_binding.project_id == _PROJECT_ID_B
    assert resolved_binding.trusted is True

    # 3. Explicit project (absolute and relative to cwd) overrides workspace binding.
    resolved_explicit_abs = resolve_project(workspace_dir, project=str(explicit_proj))
    assert resolved_explicit_abs.project_root == explicit_proj.resolve()
    assert resolved_explicit_abs.source == 'explicit'
    assert resolved_explicit_abs.project_id == 'c' * 64
    assert resolved_explicit_abs.trusted is True

    resolved_explicit_rel = resolve_project(tmp_path, project='explicit-proj')
    assert resolved_explicit_rel.project_root == explicit_proj.resolve()
    assert resolved_explicit_rel.source == 'explicit'
    assert resolved_explicit_rel.trusted is True


def test_discovery_skips_dangerous_home_ancestor_even_if_symlinked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / 'home'
    worktree = home / 'work' / 'repo'
    worktree.mkdir(parents=True)
    (home / '.ccb').mkdir()
    monkeypatch.setenv('HOME', str(home))

    with pytest.raises(ValueError) as exc_info:
        resolve_project(worktree)
    assert str(exc_info.value) == 'project_anchor_not_found'
    assert str(tmp_path) not in str(exc_info.value)

    # Even if global $HOME/.ccb is a symlink, ancestor search skips $HOME cleanly.
    shutil.rmtree(home / '.ccb')
    outside = tmp_path / 'outside'
    outside.mkdir()
    (home / '.ccb').symlink_to(outside)

    with pytest.raises(ValueError) as sym_exc:
        resolve_project(worktree)
    assert str(sym_exc.value) == 'project_anchor_not_found'


def test_discovery_merges_directory_symlink_alias_to_canonical_root(tmp_path: Path) -> None:
    real_proj = tmp_path / 'real-proj'
    (real_proj / '.ccb').mkdir(parents=True)
    alias_proj = tmp_path / 'alias-proj'
    alias_proj.symlink_to(real_proj)
    _write_identity(real_proj, project_id=_PROJECT_ID_A, bound_root=alias_proj)

    direct = resolve_project(real_proj)
    aliased = resolve_project(tmp_path, project=str(alias_proj))

    assert direct.project_root == aliased.project_root == real_proj.resolve()
    assert direct.ccb_dir == aliased.ccb_dir == (real_proj / '.ccb').resolve()
    assert direct.roots == aliased.roots == (('project', (real_proj / '.ccb').resolve()),)
    assert direct.trusted is True
    assert aliased.trusted is True


def test_missing_identity_allows_local_stats_without_writes_or_probes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_root = tmp_path / 'offline-proj'
    ccb_dir = project_root / '.ccb'
    ccb_dir.mkdir(parents=True)
    (ccb_dir / 'ccb.config').write_text('agent1:codex\n', encoding='utf-8')
    sentinel = tmp_path / 'outside-sentinel.txt'
    sentinel.write_text('untouched-secret-sentinel', encoding='utf-8')

    before_project = _tree_snapshot(project_root)
    before_sentinel = sentinel.read_bytes()

    monkeypatch.setattr(tempfile, 'gettempdir', lambda: pytest.fail('must not probe temp directory writability'))
    monkeypatch.setattr(
        process_liveness,
        'process_exists',
        lambda _pid: (_ for _ in ()).throw(AssertionError('must not probe processes')),
    )
    monkeypatch.setattr(
        socket,
        'socket',
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError('must not probe sockets')),
    )

    resolved = resolve_project(project_root)

    assert resolved.project_root == project_root.resolve()
    assert resolved.roots == (('project', ccb_dir.resolve()),)
    assert resolved.project_id is None
    assert resolved.project_slug is None
    assert resolved.identity_status == 'missing'
    assert resolved.runtime_status == 'in_project'
    assert resolved.errors_by_reason == {}
    assert resolved.trusted is False
    assert not (ccb_dir / PROJECT_IDENTITY_FILENAME).exists()
    assert not (ccb_dir / PROJECT_IDENTITY_LOCK_FILENAME).exists()
    assert _tree_snapshot(project_root) == before_project
    assert sentinel.read_bytes() == before_sentinel


def test_sanitized_value_errors_for_invalid_paths_anchors_and_bindings(tmp_path: Path) -> None:
    regular_file = tmp_path / 'not-a-dir.txt'
    regular_file.write_text('hello', encoding='utf-8')

    dangling = tmp_path / 'dangling-link'
    dangling.symlink_to(tmp_path / 'missing-target')

    loop_a = tmp_path / 'loop-a'
    loop_b = tmp_path / 'loop-b'
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)

    for bad_cwd in (tmp_path / 'missing', regular_file, dangling, loop_a, '', '   ', 'a\x00b'):
        with pytest.raises(ValueError) as exc_info:
            resolve_project(bad_cwd)
        assert str(exc_info.value) == 'invalid_cwd'
        assert str(exc_info.value) in DISCOVERY_ERROR_CODES
        assert str(tmp_path) not in str(exc_info.value)

    for bad_project in (tmp_path / 'missing', regular_file, dangling, loop_a, '', '   ', 'a\x00b'):
        with pytest.raises(ValueError) as exc_info:
            resolve_project(tmp_path, project=bad_project)
        assert str(exc_info.value) == 'invalid_project_path'
        assert str(tmp_path) not in str(exc_info.value)

    no_anchor = tmp_path / 'no-anchor'
    no_anchor.mkdir()
    with pytest.raises(ValueError) as exc_info:
        resolve_project(tmp_path, project=str(no_anchor))
    assert str(exc_info.value) == 'project_anchor_not_found'

    file_anchor = tmp_path / 'file-anchor'
    file_anchor.mkdir()
    (file_anchor / '.ccb').write_text('not a dir', encoding='utf-8')
    with pytest.raises(ValueError) as exc_info:
        resolve_project(file_anchor)
    assert str(exc_info.value) == 'project_anchor_invalid'

    # Workspace binding errors: symlink, corrupt JSON, relative target, missing target.
    valid_proj = tmp_path / 'valid-proj'
    (valid_proj / '.ccb').mkdir(parents=True)
    outside_binding = tmp_path / 'outside-binding.json'
    _write_json(outside_binding, {'target_project': str(valid_proj)})

    ws_symlink = tmp_path / 'ws-symlink'
    ws_symlink.mkdir()
    (ws_symlink / WORKSPACE_BINDING_FILENAME).symlink_to(outside_binding)
    with pytest.raises(ValueError) as exc_info:
        resolve_project(ws_symlink)
    assert str(exc_info.value) == 'workspace_binding_symlink'

    ws_corrupt = tmp_path / 'ws-corrupt'
    ws_corrupt.mkdir()
    (ws_corrupt / WORKSPACE_BINDING_FILENAME).write_text('{bad json', encoding='utf-8')
    with pytest.raises(ValueError) as exc_info:
        resolve_project(ws_corrupt)
    assert str(exc_info.value) == 'workspace_binding_invalid'

    ws_relative = tmp_path / 'ws-relative'
    ws_relative.mkdir()
    _write_json(ws_relative / WORKSPACE_BINDING_FILENAME, {'target_project': 'relative/proj'})
    with pytest.raises(ValueError) as exc_info:
        resolve_project(ws_relative)
    assert str(exc_info.value) == 'workspace_binding_invalid'

    ws_missing_target = tmp_path / 'ws-missing-target'
    ws_missing_target.mkdir()
    _write_json(
        ws_missing_target / WORKSPACE_BINDING_FILENAME,
        {'target_project': str(tmp_path / 'nonexistent-target')},
    )
    with pytest.raises(ValueError) as exc_info:
        resolve_project(ws_missing_target)
    assert str(exc_info.value) == 'workspace_binding_invalid'


def test_anchor_symlink_variants_are_rejected_without_following(tmp_path: Path) -> None:
    outside_ccb = tmp_path / 'outside-ccb'
    outside_ccb.mkdir()
    (outside_ccb / 'sentinel.txt').write_text('secret', encoding='utf-8')

    # 1. Symlink to outside directory (explicit and ancestor search).
    proj_escape = tmp_path / 'proj-escape'
    nested = proj_escape / 'sub'
    nested.mkdir(parents=True)
    (proj_escape / '.ccb').symlink_to(outside_ccb)

    for call in (
        lambda: resolve_project(nested),
        lambda: resolve_project(tmp_path, project=str(proj_escape)),
    ):
        with pytest.raises(ValueError) as exc_info:
            call()
        assert str(exc_info.value) == 'project_anchor_symlink'
        assert str(tmp_path) not in str(exc_info.value)

    # 2. Dangling .ccb symlink.
    proj_dangling = tmp_path / 'proj-dangling'
    proj_dangling.mkdir()
    (proj_dangling / '.ccb').symlink_to(tmp_path / 'does-not-exist')
    with pytest.raises(ValueError) as exc_info:
        resolve_project(proj_dangling)
    assert str(exc_info.value) == 'project_anchor_symlink'

    # 3. Self-referencing .ccb symlink loop.
    proj_loop = tmp_path / 'proj-loop'
    proj_loop.mkdir()
    (proj_loop / '.ccb').symlink_to(proj_loop / '.ccb')
    with pytest.raises(ValueError) as exc_info:
        resolve_project(proj_loop)
    assert str(exc_info.value) == 'project_anchor_symlink'

    # 4. Workspace binding pointing to a project with symlinked .ccb.
    ws = tmp_path / 'ws-to-symlink-anchor'
    ws.mkdir()
    _write_json(ws / WORKSPACE_BINDING_FILENAME, {'target_project': str(proj_escape)})
    with pytest.raises(ValueError) as exc_info:
        resolve_project(ws)
    assert str(exc_info.value) == 'project_anchor_symlink'


def test_identity_symlink_and_corrupt_files_mark_untrusted_without_following(tmp_path: Path) -> None:
    # Symlinked project.identity.json pointing to another project's valid identity.
    other = tmp_path / 'other-proj'
    (other / '.ccb').mkdir(parents=True)
    other_id_path = _write_identity(other, project_id=_PROJECT_ID_B)

    proj_sym = tmp_path / 'proj-sym'
    (proj_sym / '.ccb').mkdir(parents=True)
    (proj_sym / '.ccb' / PROJECT_IDENTITY_FILENAME).symlink_to(other_id_path)

    resolved_sym = resolve_project(proj_sym)
    assert resolved_sym.project_root == proj_sym.resolve()
    assert resolved_sym.roots == (('project', (proj_sym / '.ccb').resolve()),)
    assert resolved_sym.project_id is None
    assert resolved_sym.identity_status == 'symlink'
    assert resolved_sym.runtime_status == 'skipped'
    assert resolved_sym.errors_by_reason == {'identity_symlink': 1}
    assert resolved_sym.trusted is False

    (other / 'alias').hardlink_to(other_id_path)
    linked = resolve_project(other)
    assert not linked.trusted and linked.project_id is None
    assert linked.errors_by_reason == {'identity_corrupt': 1}

    # Corrupt JSON.
    proj_corrupt = tmp_path / 'proj-corrupt'
    (proj_corrupt / '.ccb').mkdir(parents=True)
    (proj_corrupt / '.ccb' / PROJECT_IDENTITY_FILENAME).write_text('{broken', encoding='utf-8')
    resolved_corrupt = resolve_project(proj_corrupt)
    assert resolved_corrupt.project_id is None
    assert resolved_corrupt.identity_status == 'corrupt'
    assert resolved_corrupt.errors_by_reason == {'identity_corrupt': 1}
    assert resolved_corrupt.trusted is False

    # Bool schema_version or non-regular file (directory).
    proj_bool = tmp_path / 'proj-bool'
    (proj_bool / '.ccb').mkdir(parents=True)
    _write_json(
        proj_bool / '.ccb' / PROJECT_IDENTITY_FILENAME,
        {
            'schema_version': True,
            'record_type': PROJECT_IDENTITY_RECORD_TYPE,
            'project_id': _PROJECT_ID_A,
            'project_slug': 'demo-aaaaaaaa',
            'created_at': '2026-12-01T00:00:00Z',
            'bound_root': str(proj_bool.resolve()),
            'binding_epoch': 1,
            'identity_origin': 'new-random',
            'last_bound_at': '2026-12-01T00:00:00Z',
        },
    )
    resolved_bool = resolve_project(proj_bool)
    assert resolved_bool.identity_status == 'corrupt'
    assert resolved_bool.errors_by_reason == {'identity_corrupt': 1}
    assert resolved_bool.trusted is False

    proj_dir_id = tmp_path / 'proj-dir-id'
    (proj_dir_id / '.ccb' / PROJECT_IDENTITY_FILENAME).mkdir(parents=True)
    resolved_dir_id = resolve_project(proj_dir_id)
    assert resolved_dir_id.identity_status == 'corrupt'
    assert resolved_dir_id.errors_by_reason == {'identity_corrupt': 1}
    assert resolved_dir_id.trusted is False


def test_identity_relocated_and_copied_conflict_without_writes_or_probes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        process_liveness,
        'process_exists',
        lambda _pid: (_ for _ in ()).throw(AssertionError('must not probe processes')),
    )
    monkeypatch.setattr(
        socket,
        'socket',
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError('must not probe sockets')),
    )

    # 1. Renamed/relocated project (old bound_root gone).
    original = tmp_path / 'original-proj'
    (original / '.ccb').mkdir(parents=True)
    _write_identity(original, project_id=_PROJECT_ID_A)
    moved = tmp_path / 'moved-proj'
    original.rename(moved)
    before_moved = _tree_snapshot(moved)

    resolved_moved = resolve_project(moved)
    assert resolved_moved.project_root == moved.resolve()
    assert resolved_moved.identity_status == 'relocated'
    assert resolved_moved.runtime_status == 'skipped'
    assert resolved_moved.project_id == _PROJECT_ID_A
    assert resolved_moved.errors_by_reason == {'identity_relocated': 1}
    assert resolved_moved.trusted is False
    assert _tree_snapshot(moved) == before_moved

    # 2. Copied project (same ID, bound_root still exists elsewhere).
    source_proj = tmp_path / 'source-proj'
    (source_proj / '.ccb').mkdir(parents=True)
    _write_identity(source_proj, project_id=_PROJECT_ID_B)
    copied_proj = tmp_path / 'copied-proj'
    shutil.copytree(source_proj, copied_proj)

    # Even if runtime-root-ref exists on the copy, runtime root must NOT be attached.
    rt_home = tmp_path / 'rt-home'
    rt_dir = rt_home / _PROJECT_ID_B
    rt_dir.mkdir(parents=True)
    _write_runtime_ref(copied_proj / '.ccb', project_id=_PROJECT_ID_B, runtime_root=rt_dir)
    _write_runtime_marker(rt_dir, project_id=_PROJECT_ID_B, project_root=source_proj.resolve())
    monkeypatch.setenv('CCB_RUNTIME_STATE_HOME', str(rt_home))

    resolved_copy = resolve_project(copied_proj)
    assert resolved_copy.identity_status == 'conflict'
    assert resolved_copy.runtime_status == 'skipped'
    assert resolved_copy.roots == (('project', (copied_proj / '.ccb').resolve()),)
    assert resolved_copy.errors_by_reason == {'identity_conflict': 1}
    assert resolved_copy.trusted is False


def test_legacy_runtime_records_conflict_relocation_and_symlink_safety(tmp_path: Path) -> None:
    # 1. Matching legacy record without persisted identity -> local stats ok, untrusted.
    legacy_ok = tmp_path / 'legacy-ok'
    (legacy_ok / '.ccb' / 'ccbd').mkdir(parents=True)
    legacy_id = compute_legacy_project_id(legacy_ok)
    _write_json(
        legacy_ok / '.ccb' / 'ccbd' / 'lifecycle.json',
        {
            'record_type': 'ccbd_lifecycle',
            'project_id': legacy_id,
            'socket_path': str(legacy_ok / '.ccb' / 'ccbd' / 'ccbd.sock'),
        },
    )
    resolved_ok = resolve_project(legacy_ok)
    assert resolved_ok.identity_status == 'missing'
    assert resolved_ok.errors_by_reason == {}
    assert resolved_ok.trusted is False

    # 2. Disagreeing legacy IDs -> conflict.
    legacy_conflict = tmp_path / 'legacy-conflict'
    (legacy_conflict / '.ccb' / 'ccbd').mkdir(parents=True)
    _write_json(
        legacy_conflict / '.ccb' / 'ccbd' / 'lifecycle.json',
        {'record_type': 'ccbd_lifecycle', 'project_id': _PROJECT_ID_A},
    )
    _write_json(
        legacy_conflict / '.ccb' / 'ccbd' / 'lease.json',
        {'record_type': 'ccbd_lease', 'project_id': _PROJECT_ID_B},
    )
    resolved_conflict = resolve_project(legacy_conflict)
    assert resolved_conflict.identity_status == 'conflict'
    assert resolved_conflict.errors_by_reason == {'identity_conflict': 1}
    assert resolved_conflict.trusted is False

    # 3. Moved legacy project (old root gone) -> relocated.
    legacy_old = tmp_path / 'legacy-old'
    (legacy_old / '.ccb' / 'ccbd').mkdir(parents=True)
    old_id = compute_legacy_project_id(legacy_old)
    _write_json(
        legacy_old / '.ccb' / 'ccbd' / 'lifecycle.json',
        {
            'record_type': 'ccbd_lifecycle',
            'project_id': old_id,
            'socket_path': str(legacy_old / '.ccb' / 'ccbd' / 'ccbd.sock'),
        },
    )
    legacy_moved = tmp_path / 'legacy-moved'
    legacy_old.rename(legacy_moved)
    resolved_moved = resolve_project(legacy_moved)
    assert resolved_moved.identity_status == 'relocated'
    assert resolved_moved.errors_by_reason == {'identity_relocated': 1}
    assert resolved_moved.trusted is False

    # 4. Symlinked legacy metadata file -> never followed, records metadata_symlink.
    outside_json = tmp_path / 'outside-lifecycle.json'
    _write_json(outside_json, {'record_type': 'ccbd_lifecycle', 'project_id': _PROJECT_ID_A})
    legacy_sym = tmp_path / 'legacy-sym'
    (legacy_sym / '.ccb' / 'ccbd').mkdir(parents=True)
    (legacy_sym / '.ccb' / 'ccbd' / 'lifecycle.json').symlink_to(outside_json)
    resolved_sym = resolve_project(legacy_sym)
    assert resolved_sym.errors_by_reason == {'metadata_symlink': 1}
    assert resolved_sym.trusted is False


def test_relocated_runtime_root_validates_allowed_bases_ref_and_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Valid under CCB_RUNTIME_STATE_HOME.
    proj_env = tmp_path / 'proj-env'
    (proj_env / '.ccb').mkdir(parents=True)
    _write_identity(proj_env, project_id=_PROJECT_ID_A)
    rt_home = tmp_path / 'rt-home'
    rt_root_env = rt_home / _PROJECT_ID_A
    rt_root_env.mkdir(parents=True)
    _write_runtime_ref(proj_env / '.ccb', project_id=_PROJECT_ID_A, runtime_root=rt_root_env)
    _write_runtime_marker(rt_root_env, project_id=_PROJECT_ID_A, project_root=proj_env.resolve())
    monkeypatch.setenv('CCB_RUNTIME_STATE_HOME', str(rt_home))

    resolved_env = resolve_project(proj_env)
    assert resolved_env.roots == (
        ('project', (proj_env / '.ccb').resolve()),
        ('runtime', rt_root_env.resolve()),
    )
    assert resolved_env.runtime_root == rt_root_env.resolve()
    assert resolved_env.runtime_status == 'ok'
    assert resolved_env.errors_by_reason == {}
    assert resolved_env.trusted is True

    # 2. Valid under XDG_STATE_HOME/ccb/projects/<project_id>.
    monkeypatch.delenv('CCB_RUNTIME_STATE_HOME', raising=False)
    xdg_state = tmp_path / 'xdg-state'
    monkeypatch.setenv('XDG_STATE_HOME', str(xdg_state))
    proj_xdg = tmp_path / 'proj-xdg'
    (proj_xdg / '.ccb').mkdir(parents=True)
    _write_identity(proj_xdg, project_id=_PROJECT_ID_B)
    rt_root_xdg = xdg_state / 'ccb' / 'projects' / _PROJECT_ID_B
    rt_root_xdg.mkdir(parents=True)
    _write_runtime_ref(proj_xdg / '.ccb', project_id=_PROJECT_ID_B, runtime_root=rt_root_xdg)
    _write_runtime_marker(rt_root_xdg, project_id=_PROJECT_ID_B, project_root=proj_xdg.resolve())

    resolved_xdg = resolve_project(proj_xdg)
    assert resolved_xdg.roots == (
        ('project', (proj_xdg / '.ccb').resolve()),
        ('runtime', rt_root_xdg.resolve()),
    )
    assert resolved_xdg.runtime_status == 'ok'
    assert resolved_xdg.errors_by_reason == {}
    assert resolved_xdg.trusted is True

    # 3. Legacy relocated project (no project.identity.json): read-only includes verified runtime, trusted=False.
    proj_legacy_rt = tmp_path / 'proj-legacy-rt'
    (proj_legacy_rt / '.ccb').mkdir(parents=True)
    legacy_id = compute_legacy_project_id(proj_legacy_rt)
    rt_root_legacy = xdg_state / 'ccb' / 'projects' / legacy_id
    rt_root_legacy.mkdir(parents=True)
    _write_runtime_ref(proj_legacy_rt / '.ccb', project_id=legacy_id, runtime_root=rt_root_legacy)
    _write_runtime_marker(rt_root_legacy, project_id=legacy_id, project_root=proj_legacy_rt.resolve())

    resolved_legacy_rt = resolve_project(proj_legacy_rt)
    assert resolved_legacy_rt.roots == (
        ('project', (proj_legacy_rt / '.ccb').resolve()),
        ('runtime', rt_root_legacy.resolve()),
    )
    assert resolved_legacy_rt.identity_status == 'missing'
    assert resolved_legacy_rt.runtime_status == 'ok'
    assert resolved_legacy_rt.errors_by_reason == {}
    assert resolved_legacy_rt.trusted is False


def test_runtime_root_rejects_untrusted_base_symlink_escapes_and_marker_faults(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outside = tmp_path / 'outside-secret'
    outside.mkdir()

    # 1. runtime-root-ref pointing outside allowed bases (even with forged marker!).
    proj_oob = tmp_path / 'proj-oob'
    (proj_oob / '.ccb').mkdir(parents=True)
    _write_identity(proj_oob, project_id=_PROJECT_ID_A)
    forged_dir = tmp_path / 'arbitrary-dir'
    forged_dir.mkdir()
    _write_runtime_ref(proj_oob / '.ccb', project_id=_PROJECT_ID_A, runtime_root=forged_dir)
    _write_runtime_marker(forged_dir, project_id=_PROJECT_ID_A, project_root=proj_oob.resolve())

    resolved_oob = resolve_project(proj_oob)
    assert resolved_oob.roots == (('project', (proj_oob / '.ccb').resolve()),)
    assert resolved_oob.runtime_root is None
    assert resolved_oob.runtime_status == 'unsafe'
    assert resolved_oob.errors_by_reason == {'runtime_root_unsafe': 1}
    assert resolved_oob.trusted is False

    # 2. runtime-root-ref pointing to enclosing project_root.
    _write_runtime_ref(proj_oob / '.ccb', project_id=_PROJECT_ID_A, runtime_root=proj_oob.resolve())
    resolved_enclosing = resolve_project(proj_oob)
    assert resolved_enclosing.runtime_status == 'unsafe'
    assert resolved_enclosing.errors_by_reason == {'runtime_root_unsafe': 1}
    assert resolved_enclosing.trusted is False

    # 3. runtime-root-ref.json itself is a symlink.
    proj_ref_sym = tmp_path / 'proj-ref-sym'
    (proj_ref_sym / '.ccb').mkdir(parents=True)
    _write_identity(proj_ref_sym, project_id=_PROJECT_ID_A)
    outside_ref = tmp_path / 'outside-ref.json'
    _write_json(
        outside_ref,
        {
            'schema_version': 1,
            'record_type': path_helpers.RUNTIME_ROOT_REF_RECORD_TYPE,
            'project_id': _PROJECT_ID_A,
            'runtime_state_root': str(outside),
        },
    )
    (proj_ref_sym / '.ccb' / path_helpers.RUNTIME_ROOT_REF_FILENAME).symlink_to(outside_ref)
    resolved_ref_sym = resolve_project(proj_ref_sym)
    assert resolved_ref_sym.errors_by_reason == {'runtime_ref_symlink': 1}
    assert resolved_ref_sym.trusted is False

    # 4. Relocated runtime root itself is a symlink under CCB_RUNTIME_STATE_HOME.
    rt_home = tmp_path / 'rt-symlink-home'
    rt_home.mkdir()
    monkeypatch.setenv('CCB_RUNTIME_STATE_HOME', str(rt_home))
    proj_rt_sym = tmp_path / 'proj-rt-sym'
    (proj_rt_sym / '.ccb').mkdir(parents=True)
    _write_identity(proj_rt_sym, project_id=_PROJECT_ID_A)
    rt_link = rt_home / _PROJECT_ID_A
    rt_link.symlink_to(outside)
    _write_runtime_ref(proj_rt_sym / '.ccb', project_id=_PROJECT_ID_A, runtime_root=rt_link)

    resolved_rt_sym = resolve_project(proj_rt_sym)
    assert resolved_rt_sym.roots == (('project', (proj_rt_sym / '.ccb').resolve()),)
    assert resolved_rt_sym.runtime_status == 'unsafe'
    assert resolved_rt_sym.errors_by_reason == {'runtime_root_symlink': 1}
    assert resolved_rt_sym.trusted is False

    # 5. Parent directory of relocated runtime root under XDG_STATE_HOME is a symlink.
    monkeypatch.delenv('CCB_RUNTIME_STATE_HOME', raising=False)
    xdg_sym = tmp_path / 'xdg-parent-sym'
    xdg_sym.mkdir()
    (outside / 'projects' / _PROJECT_ID_A).mkdir(parents=True)
    _write_runtime_marker(
        outside / 'projects' / _PROJECT_ID_A,
        project_id=_PROJECT_ID_A,
        project_root=proj_rt_sym.resolve(),
    )
    (xdg_sym / 'ccb').symlink_to(outside)
    monkeypatch.setenv('XDG_STATE_HOME', str(xdg_sym))
    parent_escape_target = xdg_sym / 'ccb' / 'projects' / _PROJECT_ID_A
    _write_runtime_ref(proj_rt_sym / '.ccb', project_id=_PROJECT_ID_A, runtime_root=parent_escape_target)

    resolved_parent_sym = resolve_project(proj_rt_sym)
    assert resolved_parent_sym.roots == (('project', (proj_rt_sym / '.ccb').resolve()),)
    assert resolved_parent_sym.runtime_status == 'unsafe'
    assert resolved_parent_sym.errors_by_reason == {'runtime_root_symlink': 1}
    assert resolved_parent_sym.trusted is False

    # 6. Marker missing, symlinked, and mismatched entity (same ID, different project_root).
    xdg_clean = tmp_path / 'xdg-clean'
    monkeypatch.setenv('XDG_STATE_HOME', str(xdg_clean))
    proj_marker = tmp_path / 'proj-marker'
    (proj_marker / '.ccb').mkdir(parents=True)
    _write_identity(proj_marker, project_id=_PROJECT_ID_A)
    rt_marker_dir = xdg_clean / 'ccb' / 'projects' / _PROJECT_ID_A
    rt_marker_dir.mkdir(parents=True)
    _write_runtime_ref(proj_marker / '.ccb', project_id=_PROJECT_ID_A, runtime_root=rt_marker_dir)

    # Missing marker.
    resolved_missing_marker = resolve_project(proj_marker)
    assert resolved_missing_marker.roots == (('project', (proj_marker / '.ccb').resolve()),)
    assert resolved_missing_marker.runtime_status == 'missing'
    assert resolved_missing_marker.errors_by_reason == {'runtime_marker_missing': 1}
    assert resolved_missing_marker.trusted is False

    # Symlinked marker.
    outside_marker = tmp_path / 'outside-marker.json'
    _write_json(
        outside_marker,
        {
            'schema_version': 1,
            'record_type': path_helpers.RUNTIME_ROOT_RECORD_TYPE,
            'project_id': _PROJECT_ID_A,
            'project_root': str(proj_marker.resolve()),
            'anchor_path': str((proj_marker / '.ccb').resolve()),
            'runtime_root_path': str(rt_marker_dir.resolve()),
        },
    )
    (rt_marker_dir / path_helpers.RUNTIME_ROOT_MARKER_FILENAME).symlink_to(outside_marker)
    resolved_sym_marker = resolve_project(proj_marker)
    assert resolved_sym_marker.runtime_status == 'unsafe'
    assert resolved_sym_marker.errors_by_reason == {'runtime_marker_symlink': 1}
    assert resolved_sym_marker.trusted is False

    # Conflicting marker (same project_id, different project_root).
    (rt_marker_dir / path_helpers.RUNTIME_ROOT_MARKER_FILENAME).unlink()
    other_entity = tmp_path / 'other-entity'
    (other_entity / '.ccb').mkdir(parents=True)
    _write_runtime_marker(
        rt_marker_dir,
        project_id=_PROJECT_ID_A,
        project_root=other_entity.resolve(),
    )
    resolved_conflict_marker = resolve_project(proj_marker)
    assert resolved_conflict_marker.roots == (('project', (proj_marker / '.ccb').resolve()),)
    assert resolved_conflict_marker.runtime_status == 'conflict'
    assert resolved_conflict_marker.errors_by_reason == {'runtime_marker_conflict': 1}
    assert resolved_conflict_marker.trusted is False


def test_runtime_overlap_and_missing_ref_handling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Exact overlap: runtime-root-ref points directly at .ccb -> deduplicated, no duplicate root.
    proj_overlap = tmp_path / 'proj-overlap'
    ccb_dir = proj_overlap / '.ccb'
    ccb_dir.mkdir(parents=True)
    _write_identity(proj_overlap, project_id=_PROJECT_ID_A)
    _write_runtime_ref(ccb_dir, project_id=_PROJECT_ID_A, runtime_root=ccb_dir.resolve())

    resolved_overlap = resolve_project(proj_overlap)
    assert resolved_overlap.roots == (('project', ccb_dir.resolve()),)
    assert resolved_overlap.runtime_root is None
    assert resolved_overlap.runtime_status == 'overlap'
    assert resolved_overlap.errors_by_reason == {}
    assert resolved_overlap.trusted is False

    # 2. Nested overlap: runtime-root-ref points to a subdir inside .ccb -> deduplicated + error.
    nested_rt = ccb_dir / 'nested-runtime'
    nested_rt.mkdir()
    _write_runtime_ref(ccb_dir, project_id=_PROJECT_ID_A, runtime_root=nested_rt.resolve())
    resolved_nested = resolve_project(proj_overlap)
    assert resolved_nested.roots == (('project', ccb_dir.resolve()),)
    assert resolved_nested.runtime_status == 'overlap'
    assert resolved_nested.errors_by_reason == {'runtime_root_overlap': 1}
    assert resolved_nested.trusted is False

    # 3. CCB_RUNTIME_STATE_HOME set, runtime dir absent & no ref -> clean in_project.
    rt_home = tmp_path / 'implicit-rt-home'
    monkeypatch.setenv('CCB_RUNTIME_STATE_HOME', str(rt_home))
    proj_implicit = tmp_path / 'proj-implicit'
    (proj_implicit / '.ccb').mkdir(parents=True)
    _write_identity(proj_implicit, project_id=_PROJECT_ID_B)

    resolved_absent = resolve_project(proj_implicit)
    assert resolved_absent.roots == (('project', (proj_implicit / '.ccb').resolve()),)
    assert resolved_absent.runtime_status == 'in_project'
    assert resolved_absent.errors_by_reason == {}
    assert resolved_absent.trusted is True

    # 4. Relocated dir exists on disk under CCB_RUNTIME_STATE_HOME without runtime-root-ref.json -> fail closed.
    rt_dir = rt_home / _PROJECT_ID_B
    rt_dir.mkdir(parents=True)
    _write_runtime_marker(rt_dir, project_id=_PROJECT_ID_B, project_root=proj_implicit.resolve())

    resolved_missing_ref = resolve_project(proj_implicit)
    assert resolved_missing_ref.roots == (('project', (proj_implicit / '.ccb').resolve()),)
    assert resolved_missing_ref.runtime_status == 'missing'
    assert resolved_missing_ref.errors_by_reason == {'runtime_ref_missing': 1}
    assert resolved_missing_ref.trusted is False

    # 5. runtime-root-ref.json disagrees with CCB_RUNTIME_STATE_HOME -> runtime_ref_conflict.
    other_rt = tmp_path / 'xdg-other' / 'ccb' / 'projects' / _PROJECT_ID_B
    other_rt.mkdir(parents=True)
    _write_runtime_ref(proj_implicit / '.ccb', project_id=_PROJECT_ID_B, runtime_root=other_rt)
    resolved_env_conflict = resolve_project(proj_implicit)
    assert resolved_env_conflict.roots == (('project', (proj_implicit / '.ccb').resolve()),)
    assert resolved_env_conflict.runtime_status == 'conflict'
    assert resolved_env_conflict.errors_by_reason == {'runtime_ref_conflict': 1}
    assert resolved_env_conflict.trusted is False


def test_runtime_root_under_home_state_and_wsl_drvfs_without_ref(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Valid relocated runtime root under $HOME/.local/state/ccb/projects/<project_id>.
    home_dir = tmp_path / 'sandbox-home'
    monkeypatch.setenv('HOME', str(home_dir))
    proj_home = tmp_path / 'proj-home-state'
    (proj_home / '.ccb').mkdir(parents=True)
    _write_identity(proj_home, project_id=_PROJECT_ID_A)
    rt_home_state = home_dir / '.local' / 'state' / 'ccb' / 'projects' / _PROJECT_ID_A
    rt_home_state.mkdir(parents=True)
    _write_runtime_ref(proj_home / '.ccb', project_id=_PROJECT_ID_A, runtime_root=rt_home_state)
    _write_runtime_marker(rt_home_state, project_id=_PROJECT_ID_A, project_root=proj_home.resolve())

    resolved_home = resolve_project(proj_home)
    assert resolved_home.roots == (
        ('project', (proj_home / '.ccb').resolve()),
        ('runtime', rt_home_state.resolve()),
    )
    assert resolved_home.runtime_status == 'ok'
    assert resolved_home.errors_by_reason == {}
    assert resolved_home.trusted is True

    # 2. Simulated WSL drvfs anchor with existing unreferenced runtime dir under XDG_STATE_HOME.
    xdg_state = tmp_path / 'wsl-xdg-state'
    monkeypatch.setenv('XDG_STATE_HOME', str(xdg_state))
    proj_wsl = tmp_path / 'proj-wsl'
    (proj_wsl / '.ccb').mkdir(parents=True)
    wsl_ccb = (proj_wsl / '.ccb').resolve()
    _write_identity(proj_wsl, project_id=_PROJECT_ID_B)
    wsl_rt = xdg_state / 'ccb' / 'projects' / _PROJECT_ID_B
    wsl_rt.mkdir(parents=True)
    _write_runtime_marker(wsl_rt, project_id=_PROJECT_ID_B, project_root=proj_wsl.resolve())

    monkeypatch.setattr(
        path_helpers,
        'socket_filesystem_hint',
        lambda p: 'wsl_drvfs' if Path(p).resolve() == wsl_ccb else None,
    )
    resolved_wsl = resolve_project(proj_wsl)
    assert resolved_wsl.roots == (('project', wsl_ccb),)
    assert resolved_wsl.runtime_status == 'missing'
    assert resolved_wsl.errors_by_reason == {'runtime_ref_missing': 1}
    assert resolved_wsl.trusted is False
