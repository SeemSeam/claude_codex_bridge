"""Read-only discovery of confirmed global CCB installation and XDG cache roots.

This module intentionally restricts discovery to a fixed allowlist of known CCB
user-level installation paths and the CCB XDG cache directory:

- ``install_ccb3``: ``<home>/.local/share/ccb3/app``
- ``install_ccb2``: ``<home>/.local/share/ccb2/app``
- ``install_codex_dual``: ``<home>/.local/share/codex-dual`` (Windows:
  ``<home>/AppData/Local/codex-dual``)
- ``ccb_xdg_cache``: ``${XDG_CACHE_HOME:-<home>/.cache}/ccb`` (Windows:
  ``<home>/AppData/Local/ccb``)

No parent directory is ever scanned with wildcards or ``ccb*`` prefixes, source
checkouts are never treated as installations, arbitrary environment overrides
(such as ``CODEX_INSTALL_PREFIX`` or ``CCB_RUN_DIR``) are never treated as
authorization, and any symlink or reparse-point component is rejected.
"""

from __future__ import annotations

import errno
import json
import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path

GLOBAL_ROOT_KEYS: frozenset[str] = frozenset(
    {
        'install_ccb3',
        'install_ccb2',
        'install_codex_dual',
        'ccb_xdg_cache',
    }
)

GLOBAL_ROOT_ERROR_CODES: frozenset[str] = frozenset(
    {
        'home_unknown',
        'home_invalid',
        'home_missing',
        'home_via_symlink',
        'home_not_directory',
        'home_permission_denied',
        'home_unreadable',
        'xdg_cache_home_invalid',
        'xdg_cache_home_untrusted',
        'untrusted_install_prefix_env',
        'untrusted_run_dir_env',
        'install_via_symlink',
        'install_not_directory',
        'install_permission_denied',
        'install_unreadable',
        'install_source_checkout',
        'install_unverified',
        'cache_via_symlink',
        'cache_not_directory',
        'cache_permission_denied',
        'cache_unreadable',
        'cache_unverified',
        'global_roots_missing',
    }
)

_MAX_BUILD_INFO_BYTES = 64 * 1024
_MAX_VERSION_BYTES = 256
_MAX_CACHE_MANIFEST_BYTES = 64 * 1024
_MAX_TMUX_CACHE_BYTES = 512
_MAX_CACHE_PROBE_ENTRIES = 128
_MAX_SUBDIR_PROBE_ENTRIES = 64
_MOUNT_POINT_REPARSE_TAG = 0xA0000003  # Windows junction

_PROJECT_BUCKET_RE = re.compile(r'^[0-9a-f]{16}(?:[0-9a-f]{48})?$')
_PROJECT_ID_RE = re.compile(r'^[0-9a-f]{64}$')
_TMUX_GIT_CACHE_RE = re.compile(r'^tmux-git-[0-9]+\.cache$')
_TMUX_TS_RE = re.compile(r'^[0-9]+$')

_USER_CACHE_PROVIDERS = ('gemini', 'pi')
_LEGACY_PROJECT_CACHE_PROVIDERS = ('claude', 'gemini')
_LEGACY_DAEMON_CACHE_FILES = (
    'caskd.json',
    'gaskd.json',
    'oaskd.json',
    'laskd.json',
    'daskd.json',
    'ccbd.json',
)
_BUILD_INFO_STRING_FIELDS = (
    'version',
    'commit',
    'date',
    'build_time',
    'platform',
    'arch',
    'channel',
    'source_kind',
    'install_mode',
    'installed_at',
    'install_user_name',
    'sudo_user',
)
_VANISHED_ERRNOS = frozenset({errno.ENOENT})
_PERMISSION_ERRNOS = frozenset({errno.EACCES, errno.EPERM})
_FD_DIR_OPEN = (
    os.open in os.supports_dir_fd
    and os.scandir in os.supports_fd
    and hasattr(os, 'O_NOFOLLOW')
    and hasattr(os, 'O_DIRECTORY')
)

__all__ = [
    'GLOBAL_ROOT_ERROR_CODES',
    'GLOBAL_ROOT_KEYS',
    'discover_global_roots',
]


def discover_global_roots(
    *,
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[dict[str, Path], dict[str, int]]:
    """Return ``(roots_by_category, errors_by_reason)`` for confirmed global CCB roots."""
    source_env: Mapping[str, str] = os.environ if env is None else env
    roots: dict[str, Path] = {}
    errors: dict[str, int] = {}
    seen_identities: set[tuple[int, int]] = set()

    verified_home, home_err = _resolve_home(home=home, env=source_env)
    if home_err is not None:
        _record_error(errors, home_err)

    standard_install_specs = _install_candidate_specs(verified_home)
    standard_install_normpaths = {
        _lexical_normpath(base.joinpath(*parts))
        for _key, base, parts in standard_install_specs
    }

    cache_base, cache_base_err = _resolve_cache_base(
        verified_home=verified_home,
        env=source_env,
    )
    if cache_base_err is not None:
        _record_error(errors, cache_base_err)

    standard_cache_normpath = (
        _lexical_normpath(cache_base / 'ccb') if cache_base is not None else None
    )

    _check_untrusted_override_envs(
        source_env,
        allowed_install_paths=standard_install_normpaths,
        allowed_cache_path=standard_cache_normpath,
        errors=errors,
    )

    if verified_home is not None:
        _discover_install_roots(
            verified_home=verified_home,
            specs=standard_install_specs,
            roots=roots,
            errors=errors,
            seen_identities=seen_identities,
        )

    if cache_base is not None:
        _discover_cache_root(
            cache_base=cache_base,
            roots=roots,
            errors=errors,
            seen_identities=seen_identities,
        )

    if not roots and not errors:
        _record_error(errors, 'global_roots_missing')

    return roots, dict(sorted(errors.items()))


def _resolve_home(
    *,
    home: Path | str | None,
    env: Mapping[str, str],
) -> tuple[Path | None, str | None]:
    if home is not None:
        candidate = _parse_abs_path(home)
        if candidate is None:
            return None, 'home_invalid'
    else:
        raw = _raw_home_from_env(env)
        if raw is None:
            return None, 'home_unknown'
        candidate = _parse_abs_path(raw)
        if candidate is None:
            return None, 'home_invalid'

    if _is_dangerous_root(candidate) or _looks_like_managed_provider_home(candidate):
        return None, 'home_invalid'

    st, err = _inspect_no_symlink_dir(candidate)
    if err is not None or st is None:
        return None, _map_dir_error(err or 'unreadable', prefix='home')
    return _normalized_path(candidate), None


def _raw_home_from_env(env: Mapping[str, str]) -> str | None:
    if os.name == 'nt':
        for key in ('USERPROFILE', 'HOME'):
            value = str(env.get(key) or '').strip()
            if value:
                return value
        return None
    value = str(env.get('HOME') or '').strip()
    return value or None


def _install_candidate_specs(
    verified_home: Path | None,
) -> tuple[tuple[str, Path, tuple[str, ...]], ...]:
    if verified_home is None:
        return ()
    if os.name == 'nt':
        data_base = verified_home / 'AppData' / 'Local'
        return (('install_codex_dual', data_base, ('codex-dual',)),)
    data_base = verified_home / '.local' / 'share'
    return (
        ('install_ccb3', data_base, ('ccb3', 'app')),
        ('install_ccb2', data_base, ('ccb2', 'app')),
        ('install_codex_dual', data_base, ('codex-dual',)),
    )


def _resolve_cache_base(
    *,
    verified_home: Path | None,
    env: Mapping[str, str],
) -> tuple[Path | None, str | None]:
    if os.name == 'nt':
        if verified_home is None:
            return None, None
        return verified_home / 'AppData' / 'Local', None

    raw_xdg = str(env.get('XDG_CACHE_HOME') or '').strip()
    if raw_xdg:
        candidate = _parse_abs_path(raw_xdg)
        if candidate is None:
            return None, 'xdg_cache_home_invalid'
        if (
            _is_dangerous_root(candidate)
            or (verified_home is not None and verified_home.is_relative_to(candidate / 'ccb'))
            or _looks_like_managed_provider_home(candidate)
            or _looks_like_managed_provider_xdg_cache(candidate)
        ):
            return None, 'xdg_cache_home_untrusted'
        return _normalized_path(candidate), None

    if verified_home is None:
        return None, None
    return verified_home / '.cache', None


def _check_untrusted_override_envs(
    env: Mapping[str, str],
    *,
    allowed_install_paths: set[str],
    allowed_cache_path: str | None,
    errors: dict[str, int],
) -> None:
    raw_prefix = str(env.get('CODEX_INSTALL_PREFIX') or '').strip()
    if raw_prefix:
        parsed = _parse_abs_path(raw_prefix)
        if parsed is None or _lexical_normpath(parsed) not in allowed_install_paths:
            _record_error(errors, 'untrusted_install_prefix_env')

    raw_run_dir = str(env.get('CCB_RUN_DIR') or '').strip()
    if raw_run_dir:
        parsed = _parse_abs_path(raw_run_dir)
        if (
            parsed is None
            or allowed_cache_path is None
            or _lexical_normpath(parsed) != allowed_cache_path
        ):
            _record_error(errors, 'untrusted_run_dir_env')


def _discover_install_roots(
    *,
    verified_home: Path,
    specs: tuple[tuple[str, Path, tuple[str, ...]], ...],
    roots: dict[str, Path],
    errors: dict[str, int],
    seen_identities: set[tuple[int, int]],
) -> None:
    if not specs:
        return

    data_base = specs[0][1]
    base_rel = data_base.relative_to(verified_home).parts
    base_st, base_err = _inspect_relative_no_symlink_dir(verified_home, base_rel)
    if base_err is not None or base_st is None:
        if base_err != 'missing':
            _record_error(errors, _map_dir_error(base_err or 'unreadable', prefix='install'))
        return

    for key, _base, rel_parts in specs:
        target = _normalized_path(data_base.joinpath(*rel_parts))
        target_st, target_err = _inspect_relative_no_symlink_dir(data_base, rel_parts)
        if target_err is not None or target_st is None:
            if target_err != 'missing':
                _record_error(
                    errors,
                    _map_dir_error(target_err or 'unreadable', prefix='install'),
                )
            continue

        verify_err = _verify_install_root(
            target,
            check_parent_git=(len(rel_parts) >= 2 and rel_parts[-1] == 'app'),
        )
        if verify_err is not None:
            _record_error(errors, verify_err)
            continue

        identity = (target_st.st_dev, target_st.st_ino)
        if identity in seen_identities:
            continue
        seen_identities.add(identity)
        roots[key] = target


def _discover_cache_root(
    *,
    cache_base: Path,
    roots: dict[str, Path],
    errors: dict[str, int],
    seen_identities: set[tuple[int, int]],
) -> None:
    target = _normalized_path(cache_base / 'ccb')
    target_st, target_err = _inspect_no_symlink_dir(target)
    if target_err is not None or target_st is None:
        if target_err != 'missing':
            _record_error(errors, _map_dir_error(target_err or 'unreadable', prefix='cache'))
        return

    verify_err = _verify_cache_root(target)
    if verify_err is not None:
        _record_error(errors, verify_err)
        return

    identity = (target_st.st_dev, target_st.st_ino)
    if identity in seen_identities:
        return
    seen_identities.add(identity)
    roots['ccb_xdg_cache'] = target


def _verify_install_root(
    root: Path,
    *,
    check_parent_git: bool,
) -> str | None:
    git_markers = [root / '.git']
    if check_parent_git:
        git_markers.append(root.parent / '.git')
    for git_marker in git_markers:
        kind = _lstat_kind(git_marker)
        if kind == 'permission_denied':
            return 'install_permission_denied'
        if kind == 'unreadable':
            return 'install_unreadable'
        if kind != 'missing':
            return 'install_source_checkout'

    ccb_anchor_kind = _lstat_kind(root / '.ccb')
    if ccb_anchor_kind == 'permission_denied':
        return 'install_permission_denied'
    if ccb_anchor_kind == 'unreadable':
        return 'install_unreadable'
    if ccb_anchor_kind != 'missing':
        return 'install_unverified'

    ccb_py_kind = _lstat_single_link_file(root / 'ccb.py')
    if ccb_py_kind == 'symlink':
        return 'install_via_symlink'
    if ccb_py_kind == 'permission_denied':
        return 'install_permission_denied'
    if ccb_py_kind == 'unreadable':
        return 'install_unreadable'
    if ccb_py_kind != 'file':
        return 'install_unverified'

    lib_kind = _lstat_kind(root / 'lib')
    if lib_kind == 'symlink':
        return 'install_via_symlink'
    if lib_kind == 'permission_denied':
        return 'install_permission_denied'
    if lib_kind == 'unreadable':
        return 'install_unreadable'
    if lib_kind != 'dir':
        return 'install_unverified'

    version_bytes, version_err = _safe_read_bytes(
        root / 'VERSION',
        max_bytes=_MAX_VERSION_BYTES,
    )
    if version_err is not None or version_bytes is None:
        return _map_install_file_error(version_err or 'invalid')
    try:
        version_text = version_bytes.decode('utf-8').strip()
    except UnicodeDecodeError:
        return 'install_unverified'
    if (
        not version_text
        or '\x00' in version_text
        or '\n' in version_text
        or '\r' in version_text
        or len(version_text) > 128
    ):
        return 'install_unverified'

    build_info, build_err = _safe_read_json_dict(
        root / 'BUILD_INFO.json',
        max_bytes=_MAX_BUILD_INFO_BYTES,
    )
    if build_err is not None or build_info is None:
        return _map_install_file_error(build_err or 'invalid')

    raw_version = build_info.get('version')
    if not isinstance(raw_version, str) or raw_version.strip() != version_text:
        return 'install_unverified'

    for field in _BUILD_INFO_STRING_FIELDS:
        value = build_info.get(field)
        if value is not None and not isinstance(value, str):
            return 'install_unverified'

    install_mode = str(build_info.get('install_mode') or '').strip().lower()
    source_kind = str(build_info.get('source_kind') or '').strip().lower()
    if install_mode == 'source' or source_kind == 'source':
        return 'install_source_checkout'

    return None


def _verify_cache_root(cache_dir: Path) -> str | None:
    for forbidden in ('.git', '.ccb', 'BUILD_INFO.json'):
        kind = _lstat_kind(cache_dir / forbidden)
        if kind == 'permission_denied':
            return 'cache_permission_denied'
        if kind == 'unreadable':
            return 'cache_unreadable'
        if kind != 'missing':
            return 'cache_unverified'

    confirmed = False
    for probe in (_probe_user_provider_cache, _probe_legacy_projects_cache):
        status = probe(cache_dir)
        if status == 'confirmed':
            confirmed = True
        elif status != 'absent':
            return _map_cache_probe_error(status)
    if confirmed:
        return None

    saw_symlink = False
    saw_permission_denied = False
    saw_unreadable = False
    for probe in (_probe_role_catalog_cache, _probe_direct_cache_files):
        status = probe(cache_dir)
        if status == 'confirmed':
            return None
        if status == 'symlink':
            saw_symlink = True
        elif status == 'permission_denied':
            saw_permission_denied = True
        elif status == 'unreadable':
            saw_unreadable = True

    if saw_permission_denied:
        return 'cache_permission_denied'
    if saw_symlink:
        return 'cache_via_symlink'
    if saw_unreadable:
        return 'cache_unreadable'
    return 'cache_unverified'


def _probe_user_provider_cache(cache_dir: Path) -> str:
    provider_cache = cache_dir / 'provider-cache'
    kind = _lstat_kind(provider_cache)
    if kind in {'symlink', 'permission_denied', 'unreadable'}:
        return kind
    if kind != 'dir':
        return 'absent'

    confirmed = False
    for provider in _USER_CACHE_PROVIDERS:
        pdir = provider_cache / provider
        pkind = _lstat_kind(pdir)
        if pkind in {'symlink', 'permission_denied', 'unreadable'}:
            return pkind
        if pkind != 'dir':
            continue

        payload, err = _safe_read_json_dict(
            pdir / 'MANIFEST.json',
            max_bytes=_MAX_CACHE_MANIFEST_BYTES,
        )
        if err == 'missing':
            continue
        if err in {'symlink', 'permission_denied', 'unreadable'}:
            return err
        if payload is None or not _is_valid_user_provider_manifest(payload, provider):
            return 'corrupt'
        confirmed = True

    return 'confirmed' if confirmed else 'absent'


def _probe_legacy_projects_cache(cache_dir: Path) -> str:
    projects_dir = cache_dir / 'projects'
    kind = _lstat_kind(projects_dir)
    if kind in {'symlink', 'permission_denied', 'unreadable'}:
        return kind
    if kind != 'dir':
        return 'absent'

    entries, scan_err = _bounded_scandir(
        projects_dir,
        limit=_MAX_SUBDIR_PROBE_ENTRIES,
    )
    if scan_err in {'symlink', 'permission_denied', 'unreadable'}:
        return scan_err
    if scan_err is not None:
        return 'absent'

    confirmed = False
    for name, entry_kind in entries:
        if not _PROJECT_BUCKET_RE.fullmatch(name):
            continue
        if entry_kind == 'symlink':
            return 'symlink'
        if entry_kind != 'dir':
            continue
        bucket_cache = projects_dir / name / 'provider-cache'
        bkind = _lstat_kind(bucket_cache)
        if bkind in {'symlink', 'permission_denied', 'unreadable'}:
            return bkind
        if bkind != 'dir':
            continue
        for provider in _LEGACY_PROJECT_CACHE_PROVIDERS:
            pdir = bucket_cache / provider
            pkind = _lstat_kind(pdir)
            if pkind in {'symlink', 'permission_denied', 'unreadable'}:
                return pkind
            if pkind != 'dir':
                continue
            payload, err = _safe_read_json_dict(
                pdir / 'MANIFEST.json',
                max_bytes=_MAX_CACHE_MANIFEST_BYTES,
            )
            if err == 'missing':
                continue
            if err in {'symlink', 'permission_denied', 'unreadable'}:
                return err
            if payload is None or not _is_valid_legacy_provider_manifest(
                payload,
                provider,
                bucket_name=name,
            ):
                return 'corrupt'
            confirmed = True

    return 'confirmed' if confirmed else 'absent'


def _probe_role_catalog_cache(cache_dir: Path) -> str:
    _st, err = _inspect_relative_no_symlink_dir(
        cache_dir,
        ('role-catalogs', 'agent-roles-spec'),
    )
    if err in {'symlink', 'permission_denied', 'unreadable'}:
        return err
    if err is not None:
        return 'absent'

    spec_dir = cache_dir / 'role-catalogs' / 'agent-roles-spec'
    saw_symlink = False
    saw_permission_denied = False
    saw_unreadable = False
    for group_name in ('roles', 'reference_roles'):
        group_dir = spec_dir / group_name
        gkind = _lstat_kind(group_dir)
        if gkind == 'symlink':
            saw_symlink = True
            continue
        if gkind == 'permission_denied':
            saw_permission_denied = True
            continue
        if gkind == 'unreadable':
            saw_unreadable = True
            continue
        if gkind != 'dir':
            continue
        entries, scan_err = _bounded_scandir(group_dir, limit=_MAX_SUBDIR_PROBE_ENTRIES)
        if scan_err == 'symlink':
            saw_symlink = True
            continue
        if scan_err == 'permission_denied':
            saw_permission_denied = True
            continue
        if scan_err == 'unreadable':
            saw_unreadable = True
            continue
        for name, entry_kind in entries:
            if entry_kind == 'symlink':
                saw_symlink = True
                continue
            if entry_kind != 'dir':
                continue
            manifest_kind = _lstat_single_link_file(group_dir / name / 'role.toml')
            if manifest_kind == 'file':
                return 'confirmed'
            if manifest_kind == 'symlink':
                saw_symlink = True
            elif manifest_kind == 'permission_denied':
                saw_permission_denied = True
            elif manifest_kind == 'unreadable':
                saw_unreadable = True

    if saw_permission_denied:
        return 'permission_denied'
    if saw_symlink:
        return 'symlink'
    if saw_unreadable:
        return 'unreadable'
    return 'absent'


def _probe_direct_cache_files(cache_dir: Path) -> str:
    saw_symlink = False
    saw_permission_denied = False
    saw_unreadable = False

    for filename in _LEGACY_DAEMON_CACHE_FILES:
        payload, err = _safe_read_json_dict(
            cache_dir / filename,
            max_bytes=_MAX_CACHE_MANIFEST_BYTES,
        )
        if payload is not None and _is_valid_legacy_daemon_state(payload):
            return 'confirmed'
        if err == 'symlink':
            saw_symlink = True
        elif err == 'permission_denied':
            saw_permission_denied = True
        elif err == 'unreadable':
            saw_unreadable = True

    entries, scan_err = _bounded_scandir(cache_dir, limit=_MAX_CACHE_PROBE_ENTRIES)
    if scan_err in {'symlink', 'permission_denied', 'unreadable'}:
        return scan_err
    if scan_err is None:
        for name, entry_kind in entries:
            if not _TMUX_GIT_CACHE_RE.fullmatch(name):
                continue
            if entry_kind == 'symlink':
                saw_symlink = True
                continue
            if entry_kind != 'file':
                continue
            raw, err = _safe_read_bytes(
                cache_dir / name,
                max_bytes=_MAX_TMUX_CACHE_BYTES,
            )
            if raw is not None and _is_valid_tmux_git_cache(raw):
                return 'confirmed'
            if err == 'symlink':
                saw_symlink = True
            elif err == 'permission_denied':
                saw_permission_denied = True
            elif err == 'unreadable':
                saw_unreadable = True

    if saw_permission_denied:
        return 'permission_denied'
    if saw_symlink:
        return 'symlink'
    if saw_unreadable:
        return 'unreadable'
    return 'absent'


def _is_valid_user_provider_manifest(payload: dict[str, object], provider: str) -> bool:
    schema_version = payload.get('schema_version')
    return (
        isinstance(schema_version, int)
        and not isinstance(schema_version, bool)
        and schema_version == 1
        and payload.get('record_type') == 'ccb_user_provider_cache_manifest'
        and payload.get('provider') == provider
        and payload.get('scope') == 'user'
    )


def _is_valid_legacy_provider_manifest(
    payload: dict[str, object],
    provider: str,
    *,
    bucket_name: str,
) -> bool:
    schema_version = payload.get('schema_version')
    if not isinstance(schema_version, int) or isinstance(schema_version, bool) or schema_version != 1:
        return False
    if payload.get('record_type') != 'ccb_external_provider_cache_manifest':
        return False
    if payload.get('provider') != provider:
        return False
    raw_project_id = payload.get('project_id')
    if not isinstance(raw_project_id, str):
        return False
    project_id = raw_project_id.strip().lower()
    if not _PROJECT_ID_RE.match(project_id):
        return False
    if len(bucket_name) == 16:
        return project_id[:16] == bucket_name
    return project_id == bucket_name


def _is_valid_legacy_daemon_state(payload: dict[str, object]) -> bool:
    pid = payload.get('pid')
    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        return True
    for key in ('socket', 'started_at'):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return True
    return False


def _is_valid_tmux_git_cache(raw: bytes) -> bool:
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        return False
    lines = text.splitlines()
    return len(lines) >= 2 and bool(_TMUX_TS_RE.match(lines[0].strip())) and bool(lines[1].strip())


def _map_cache_probe_error(status: str) -> str:
    if status == 'symlink':
        return 'cache_via_symlink'
    if status == 'permission_denied':
        return 'cache_permission_denied'
    if status == 'unreadable':
        return 'cache_unreadable'
    return 'cache_unverified'


def _bounded_scandir(
    directory: Path,
    *,
    limit: int,
) -> tuple[list[tuple[str, str]], str | None]:
    results: list[tuple[str, str]] = []
    fd: int | None = None
    try:
        if _FD_DIR_OPEN:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0)
            fd = os.open(directory, flags)
            iterator = os.scandir(fd)
        else:
            st = os.lstat(directory)
            if _is_link(st):
                return [], 'symlink'
            if not stat.S_ISDIR(st.st_mode):
                return [], 'not_dir'
            iterator = os.scandir(directory)
        with iterator as entries:
            for count, entry in enumerate(entries):
                if count >= limit:
                    return [], 'unreadable'
                try:
                    st = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if _is_link(st):
                    kind = 'symlink'
                elif stat.S_ISDIR(st.st_mode):
                    kind = 'dir'
                elif stat.S_ISREG(st.st_mode):
                    kind = 'file'
                else:
                    kind = 'other'
                results.append((entry.name, kind))
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return [], 'symlink'
        if exc.errno in _PERMISSION_ERRNOS:
            return [], 'permission_denied'
        if exc.errno in _VANISHED_ERRNOS:
            return [], 'missing'
        return [], 'unreadable'
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    return results, None


def _inspect_no_symlink_dir(path: Path) -> tuple[os.stat_result | None, str | None]:
    current = Path(path.anchor)
    st, err = _lstat_dir_component(current)
    if err is not None:
        return None, err
    for part in path.parts[1:]:
        current = current / part
        st, err = _lstat_dir_component(current)
        if err is not None:
            return None, err
    return st, None


def _inspect_relative_no_symlink_dir(
    base: Path,
    relative_parts: tuple[str, ...],
) -> tuple[os.stat_result | None, str | None]:
    current = base
    st: os.stat_result | None = None
    for part in relative_parts:
        current = current / part
        st, err = _lstat_dir_component(current)
        if err is not None:
            return None, err
    if st is None:
        return _lstat_dir_component(base)
    return st, None


def _lstat_dir_component(path: Path) -> tuple[os.stat_result | None, str | None]:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, 'missing'
    except NotADirectoryError:
        return None, 'not_dir'
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, 'symlink'
        if exc.errno in _PERMISSION_ERRNOS:
            return None, 'permission_denied'
        return None, 'unreadable'
    if _is_link(st):
        return None, 'symlink'
    if not stat.S_ISDIR(st.st_mode):
        return None, 'not_dir'
    return st, None


def _lstat_kind(path: Path) -> str:
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return 'missing'
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return 'symlink'
        if exc.errno in _PERMISSION_ERRNOS:
            return 'permission_denied'
        return 'unreadable'
    if _is_link(st):
        return 'symlink'
    if stat.S_ISDIR(st.st_mode):
        return 'dir'
    if stat.S_ISREG(st.st_mode):
        return 'file'
    return 'other'


def _lstat_single_link_file(path: Path) -> str:
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return 'missing'
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return 'symlink'
        if exc.errno in _PERMISSION_ERRNOS:
            return 'permission_denied'
        return 'unreadable'
    if _is_link(st):
        return 'symlink'
    if stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_size > 0:
        return 'file'
    return 'other'


def _safe_read_bytes(
    path: Path,
    *,
    max_bytes: int,
) -> tuple[bytes | None, str | None]:
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None, 'missing'
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, 'symlink'
        if exc.errno in _PERMISSION_ERRNOS:
            return None, 'permission_denied'
        return None, 'unreadable'

    if _is_link(st):
        return None, 'symlink'
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        return None, 'not_regular'
    if st.st_size > max_bytes:
        return None, 'corrupt'

    flags = (
        os.O_RDONLY
        | getattr(os, 'O_NOFOLLOW', 0)
        | getattr(os, 'O_CLOEXEC', 0)
        | getattr(os, 'O_NONBLOCK', 0)
    )
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None, 'missing'
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, 'symlink'
        if exc.errno in _PERMISSION_ERRNOS:
            return None, 'permission_denied'
        return None, 'unreadable'

    try:
        with os.fdopen(fd, 'rb') as handle:
            fst = os.fstat(handle.fileno())
            if (
                not stat.S_ISREG(fst.st_mode)
                or fst.st_nlink != 1
                or not os.path.samestat(st, fst)
            ):
                return None, 'not_regular'
            raw = handle.read(max_bytes + 1)
    except OSError as exc:
        if exc.errno in _PERMISSION_ERRNOS:
            return None, 'permission_denied'
        return None, 'unreadable'

    if len(raw) > max_bytes:
        return None, 'corrupt'
    return raw, None


def _safe_read_json_dict(
    path: Path,
    *,
    max_bytes: int,
) -> tuple[dict[str, object] | None, str | None]:
    raw, err = _safe_read_bytes(path, max_bytes=max_bytes)
    if err is not None or raw is None:
        return None, err
    try:
        data = json.loads(raw.decode('utf-8'))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None, 'corrupt'
    if not isinstance(data, dict):
        return None, 'corrupt'
    return data, None


def _parse_abs_path(value: Path | str) -> Path | None:
    if not isinstance(value, (Path, str)):
        return None
    raw = str(value).strip()
    if not raw or '\x00' in raw:
        return None
    try:
        candidate = Path(raw)
    except Exception:
        return None
    if not candidate.is_absolute() or '..' in candidate.parts:
        return None
    return _normalized_path(candidate)


def _normalized_path(path: Path) -> Path:
    return Path(os.path.normpath(str(path)))


def _lexical_normpath(path: Path) -> str:
    return os.path.normpath(os.path.normcase(str(path)))


def _is_dangerous_root(path: Path) -> bool:
    return path == path.parent


def _looks_like_managed_provider_home(path: Path) -> bool:
    parts = path.parts
    for index in range(0, max(len(parts) - 4, 0)):
        if parts[index] != 'agents':
            continue
        if parts[index + 2] == 'provider-state' and parts[index + 4] == 'home':
            return True
    return False


def _looks_like_managed_provider_xdg_cache(path: Path) -> bool:
    parts = path.parts
    for index, part in enumerate(parts):
        if part != 'ccb':
            continue
        tail = parts[index + 1:]
        if len(tail) >= 3 and tail[0] == 'provider-cache' and tail[1] in _USER_CACHE_PROVIDERS and tail[2] == 'xdg':
            return True
        if len(tail) >= 5 and tail[0] == 'projects' and tail[2:5] == ('provider-cache', 'gemini', 'xdg'):
            return True
    return False


def _is_link(st: os.stat_result) -> bool:
    return (
        stat.S_ISLNK(st.st_mode)
        or getattr(st, 'st_reparse_tag', 0) == _MOUNT_POINT_REPARSE_TAG
    )


def _map_dir_error(err: str, *, prefix: str) -> str:
    mapping = {
        'missing': f'{prefix}_missing',
        'symlink': f'{prefix}_via_symlink',
        'not_dir': f'{prefix}_not_directory',
        'permission_denied': f'{prefix}_permission_denied',
        'unreadable': f'{prefix}_unreadable',
    }
    return mapping.get(err, f'{prefix}_unreadable')


def _map_install_file_error(err: str) -> str:
    if err == 'symlink':
        return 'install_via_symlink'
    if err == 'permission_denied':
        return 'install_permission_denied'
    if err == 'unreadable':
        return 'install_unreadable'
    return 'install_unverified'


def _record_error(errors: dict[str, int], reason: str) -> None:
    errors[reason] = errors.get(reason, 0) + 1
