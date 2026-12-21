from __future__ import annotations

from dataclasses import dataclass
import errno
import json
import os
from pathlib import Path
import re
import stat
from typing import Any

from project.discovery import (
    CCB_DIRNAME,
    WORKSPACE_BINDING_FILENAME,
)
from project.identity_store import (
    PROJECT_IDENTITY_FILENAME,
    PROJECT_IDENTITY_SCHEMA_VERSION,
    ProjectIdentity,
)
from project.ids import compute_legacy_project_id
import storage.path_helpers as path_helpers


DISCOVERY_ERROR_CODES = frozenset(
    {
        'invalid_cwd',
        'invalid_project_path',
        'project_anchor_not_found',
        'project_anchor_invalid',
        'project_anchor_symlink',
        'workspace_binding_symlink',
        'workspace_binding_invalid',
    }
)

_MAX_METADATA_BYTES = 256 * 1024
_PROJECT_ID_RE = re.compile(r'^[0-9a-f]{64}$')
_LEGACY_CCBD_FILES = (
    'lifecycle.json',
    'lease.json',
    'keeper.json',
    'state.json',
)
_EVIDENCE_PATH_FIELDS = (
    'project_root',
    'anchor_path',
    'socket_path',
    'tmux_socket_path',
    'workspace_path',
    'runtime_root',
    'session_file',
)


@dataclass(frozen=True)
class ResourceProject:
    """Read-only resolved project scope for resource accounting and write-path trust checks.

    Write entry points MUST require ``project.trusted is True`` (meaning persisted
    project identity exists, is not symlinked, matches ``project_root``, and
    relocated runtime references/markers have no errors or conflicts).
    """

    project_root: Path
    ccb_dir: Path
    roots: tuple[tuple[str, Path], ...]
    errors_by_reason: dict[str, int]
    trusted: bool
    source: str
    project_id: str | None = None
    project_slug: str | None = None
    identity_status: str = 'missing'
    runtime_root: Path | None = None
    runtime_status: str = 'in_project'


@dataclass(frozen=True)
class _IdentityInspection:
    identity: ProjectIdentity | None
    identity_status: str
    effective_project_id: str | None


def resolve_project(
    cwd: Path | str,
    project: str | Path | None = None,
) -> ResourceProject:
    """Resolve a project's storage roots strictly read-only without writes or probes.

    Discovery order matches ``ProjectResolver``:
    1. Explicit ``project`` path (must directly contain a real ``.ccb`` directory).
    2. Nearest ancestor/current ``.ccb-workspace.json`` workspace binding.
    3. Nearest ancestor/current ``.ccb`` anchor (skipping dangerous ancestors).

    Raises ``ValueError`` with a sanitized code from ``DISCOVERY_ERROR_CODES`` when
    the project anchor cannot be resolved or is unsafe (e.g. symlinked ``.ccb``).
    Metadata faults on a valid ``.ccb`` anchor are recorded in ``errors_by_reason``
    with ``trusted=False`` so read-only local accounting remains available.
    """
    project_root, ccb_dir, source = _discover_anchor(cwd, project)
    errors: dict[str, int] = {}

    identity_info = _inspect_identity(project_root, ccb_dir, errors)
    runtime_root, runtime_status = _inspect_runtime_root(
        project_root,
        ccb_dir,
        identity_info.effective_project_id,
        errors,
    )

    roots: list[tuple[str, Path]] = [('project', ccb_dir)]
    if runtime_root is not None:
        roots.append(('runtime', runtime_root))

    trusted = (
        identity_info.identity_status == 'ok'
        and runtime_status in {'in_project', 'ok'}
        and not errors
    )

    return ResourceProject(
        project_root=project_root,
        ccb_dir=ccb_dir,
        roots=tuple(roots),
        errors_by_reason=errors,
        trusted=trusted,
        source=source,
        project_id=identity_info.identity.project_id if identity_info.identity is not None else None,
        project_slug=identity_info.identity.project_slug if identity_info.identity is not None else None,
        identity_status=identity_info.identity_status,
        runtime_root=runtime_root,
        runtime_status=runtime_status,
    )


def _discover_anchor(
    cwd: Path | str,
    project: str | Path | None,
) -> tuple[Path, Path, str]:
    if project is not None:
        explicit_path = _parse_input_path(project, error_code='invalid_project_path')
        if not explicit_path.is_absolute():
            current = _resolve_existing_dir(
                _parse_input_path(cwd, error_code='invalid_cwd'),
                error_code='invalid_cwd',
            )
            explicit_path = current / explicit_path
        root = _resolve_existing_dir(explicit_path, error_code='invalid_project_path')
        ccb_dir = _require_safe_anchor_dir(root)
        return root, ccb_dir, 'explicit'

    current = _resolve_existing_dir(
        _parse_input_path(cwd, error_code='invalid_cwd'),
        error_code='invalid_cwd',
    )

    binding_target = _find_workspace_binding_target(current)
    if binding_target is not None:
        ccb_dir = _require_safe_anchor_dir(binding_target)
        return binding_target, ccb_dir, 'workspace-binding'

    anchor_root = _find_nearest_safe_anchor(current)
    if anchor_root is not None:
        return anchor_root, anchor_root / CCB_DIRNAME, 'anchor'

    raise ValueError('project_anchor_not_found')


def _parse_input_path(raw: Path | str, *, error_code: str) -> Path:
    if not isinstance(raw, (Path, str)):
        raise ValueError(error_code)
    text = str(raw).strip()
    if not text or '\x00' in text:
        raise ValueError(error_code)
    try:
        return Path(text).expanduser()
    except Exception as exc:
        raise ValueError(error_code) from exc


def _resolve_existing_dir(path: Path, *, error_code: str) -> Path:
    try:
        resolved = path.resolve(strict=True)
        st = os.lstat(resolved)
    except (FileNotFoundError, NotADirectoryError, RuntimeError, OSError, ValueError) as exc:
        raise ValueError(error_code) from exc
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError(error_code)
    return resolved


def _require_safe_anchor_dir(project_root: Path) -> Path:
    ccb_dir, err = _check_no_symlink_components(
        project_root,
        (CCB_DIRNAME,),
        expect_dir=True,
    )
    if err is None and ccb_dir is not None:
        return ccb_dir
    if err == 'missing':
        raise ValueError('project_anchor_not_found')
    if err == 'symlink':
        raise ValueError('project_anchor_symlink')
    raise ValueError('project_anchor_invalid')


def _find_workspace_binding_target(current: Path) -> Path | None:
    for root in (current, *current.parents):
        if root != current and _is_dangerous_root(root):
            continue
        candidate = root / WORKSPACE_BINDING_FILENAME
        payload, err = _safe_read_json_file(candidate)
        if err == 'missing':
            continue
        if err == 'symlink':
            raise ValueError('workspace_binding_symlink')
        if err is not None or payload is None:
            raise ValueError('workspace_binding_invalid')
        raw_target = payload.get('target_project')
        if not isinstance(raw_target, str):
            raise ValueError('workspace_binding_invalid')
        target_text = raw_target.strip()
        if not target_text or '\x00' in target_text:
            raise ValueError('workspace_binding_invalid')
        try:
            target_path = Path(target_text).expanduser()
        except Exception as exc:
            raise ValueError('workspace_binding_invalid') from exc
        if not target_path.is_absolute():
            raise ValueError('workspace_binding_invalid')
        return _resolve_existing_dir(target_path, error_code='workspace_binding_invalid')
    return None


def _find_nearest_safe_anchor(current: Path) -> Path | None:
    for root in (current, *current.parents):
        if root != current and _is_dangerous_root(root):
            continue
        _ccb_dir, err = _check_no_symlink_components(
            root,
            (CCB_DIRNAME,),
            expect_dir=True,
        )
        if err == 'missing':
            continue
        if err == 'symlink':
            raise ValueError('project_anchor_symlink')
        if err is not None:
            raise ValueError('project_anchor_invalid')
        return root
    return None


def _is_dangerous_root(root: Path) -> bool:
    # tempfile.gettempdir() tests writability by creating a file on first use.
    if root == root.parent:
        return True
    candidates = [os.environ.get(key) for key in ('TMPDIR', 'TEMP', 'TMP')]
    if os.name == 'posix':
        candidates.extend(('/tmp', '/var/tmp', '/usr/tmp'))
    try:
        candidates.append(str(Path.home()))
    except RuntimeError:
        pass
    for candidate in candidates:
        if not candidate:
            continue
        try:
            if root == Path(candidate).resolve():
                return True
        except (OSError, RuntimeError):
            continue
    return False


def _inspect_identity(
    project_root: Path,
    ccb_dir: Path,
    errors: dict[str, int],
) -> _IdentityInspection:
    identity_path = ccb_dir / PROJECT_IDENTITY_FILENAME
    payload, err = _safe_read_json_file(identity_path)

    if err == 'symlink':
        _record_error(errors, 'identity_symlink')
        return _IdentityInspection(None, 'symlink', None)
    if err == 'unreadable':
        _record_error(errors, 'identity_unreadable')
        return _IdentityInspection(None, 'corrupt', None)
    if err in {'not_regular', 'corrupt'}:
        _record_error(errors, 'identity_corrupt')
        return _IdentityInspection(None, 'corrupt', None)

    if err is None and payload is not None:
        identity = _parse_identity_record(payload)
        if identity is None:
            _record_error(errors, 'identity_corrupt')
            return _IdentityInspection(None, 'corrupt', None)
        status = _verify_identity_binding(identity, project_root)
        if status == 'ok':
            return _IdentityInspection(identity, 'ok', identity.project_id)
        if status == 'relocated':
            _record_error(errors, 'identity_relocated')
            return _IdentityInspection(identity, 'relocated', None)
        _record_error(errors, 'identity_conflict')
        return _IdentityInspection(identity, 'conflict', None)

    # Persisted identity file is absent: inspect legacy runtime records strictly read-only.
    return _inspect_missing_identity(project_root, ccb_dir, errors)


def _parse_identity_record(payload: dict[str, Any]) -> ProjectIdentity | None:
    schema_version = payload.get('schema_version')
    if isinstance(schema_version, bool) or schema_version != PROJECT_IDENTITY_SCHEMA_VERSION:
        return None
    binding_epoch = payload.get('binding_epoch')
    if isinstance(binding_epoch, bool) or not isinstance(binding_epoch, int):
        return None
    required_strings = (
        'project_id',
        'project_slug',
        'created_at',
        'bound_root',
        'identity_origin',
        'last_bound_at',
    )
    for field in required_strings:
        value = payload.get(field)
        if not isinstance(value, str) or '\x00' in value:
            return None
    legacy_ids = payload.get('legacy_project_ids')
    if legacy_ids is not None:
        if not isinstance(legacy_ids, list) or any(
            not isinstance(item, str) for item in legacy_ids
        ):
            return None
    try:
        return ProjectIdentity.from_record(payload)
    except Exception:
        return None


def _verify_identity_binding(identity: ProjectIdentity, project_root: Path) -> str:
    try:
        raw_bound = Path(identity.bound_root).expanduser()
    except Exception:
        return 'conflict'
    if not raw_bound.is_absolute():
        return 'conflict'
    try:
        recorded_resolved = raw_bound.resolve(strict=True)
    except FileNotFoundError:
        return 'relocated' if _path_definitely_absent(raw_bound) else 'conflict'
    except (RuntimeError, OSError):
        return 'conflict'
    if recorded_resolved == project_root or _same_existing_dir(recorded_resolved, project_root):
        return 'ok'
    return 'conflict'


def _inspect_missing_identity(
    project_root: Path,
    ccb_dir: Path,
    errors: dict[str, int],
) -> _IdentityInspection:
    legacy_current_id = compute_legacy_project_id(project_root)
    project_ids, roots = _collect_legacy_runtime_evidence(ccb_dir, errors)

    if len(project_ids) > 1:
        _record_error(errors, 'identity_conflict')
        return _IdentityInspection(None, 'conflict', None)

    if len(project_ids) == 1:
        recorded_id = project_ids[0]
        if recorded_id == legacy_current_id:
            return _IdentityInspection(None, 'missing', legacy_current_id)
        if len(roots) == 1 and _path_definitely_absent(roots[0]):
            _record_error(errors, 'identity_relocated')
            return _IdentityInspection(None, 'relocated', None)
        _record_error(errors, 'identity_conflict')
        return _IdentityInspection(None, 'conflict', None)

    return _IdentityInspection(None, 'missing', legacy_current_id)


def _collect_legacy_runtime_evidence(
    ccb_dir: Path,
    errors: dict[str, int],
) -> tuple[tuple[str, ...], tuple[Path, ...]]:
    records: list[dict[str, Any]] = []

    ccbd_dir, ccbd_err = _check_no_symlink_components(ccb_dir, ('ccbd',), expect_dir=True)
    if ccbd_err == 'symlink':
        _record_error(errors, 'metadata_symlink')
    elif ccbd_err is None and ccbd_dir is not None:
        for filename in _LEGACY_CCBD_FILES:
            payload, err = _safe_read_json_file(ccbd_dir / filename)
            if err == 'symlink':
                _record_error(errors, 'metadata_symlink')
            elif err is None and payload is not None:
                records.append(payload)

    agents_dir, agents_err = _check_no_symlink_components(ccb_dir, ('agents',), expect_dir=True)
    if agents_err == 'symlink':
        _record_error(errors, 'metadata_symlink')
    elif agents_err is None and agents_dir is not None:
        try:
            with os.scandir(agents_dir) as entries:
                agent_entries = sorted(entries, key=lambda entry: entry.name)
        except OSError:
            agent_entries = []
        for entry in agent_entries:
            try:
                if entry.is_symlink():
                    continue
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            payload, err = _safe_read_json_file(Path(entry.path) / 'runtime.json')
            if err == 'symlink':
                _record_error(errors, 'metadata_symlink')
            elif err is None and payload is not None:
                records.append(payload)

    project_ids: set[str] = set()
    roots: set[Path] = set()
    for record in records:
        project_id = record.get('project_id')
        if isinstance(project_id, str):
            stripped = project_id.strip()
            if _PROJECT_ID_RE.fullmatch(stripped):
                project_ids.add(stripped)
        for field in _EVIDENCE_PATH_FIELDS:
            root = _project_root_from_path_value(record.get(field))
            if root is not None:
                roots.add(root)

    return tuple(sorted(project_ids)), tuple(sorted(roots, key=str))


def _project_root_from_path_value(raw: object) -> Path | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or '\x00' in text:
        return None
    normalized = text.replace('\\', '/').rstrip('/')
    marker = f'/{CCB_DIRNAME}'
    index = normalized.rfind(marker)
    if index <= 0:
        return None
    try:
        return Path(normalized[:index]).expanduser()
    except Exception:
        return None


def _path_definitely_absent(path: Path) -> bool:
    try:
        os.lstat(path)
        return False
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _inspect_runtime_root(
    project_root: Path,
    ccb_dir: Path,
    expected_project_id: str | None,
    errors: dict[str, int],
) -> tuple[Path | None, str]:
    if expected_project_id is None:
        return None, 'skipped'

    env_runtime_home = _absolute_env_path('CCB_RUNTIME_STATE_HOME')
    ref_path = ccb_dir / path_helpers.RUNTIME_ROOT_REF_FILENAME
    ref_payload, ref_err = _safe_read_json_file(ref_path)

    if ref_err == 'symlink':
        _record_error(errors, 'runtime_ref_symlink')
        return None, 'invalid'
    if ref_err == 'unreadable':
        _record_error(errors, 'runtime_ref_unreadable')
        return None, 'invalid'
    if ref_err in {'not_regular', 'corrupt'}:
        _record_error(errors, 'runtime_ref_invalid')
        return None, 'invalid'

    if ref_err is None and ref_payload is not None:
        ref_root, parse_err = _parse_runtime_ref_payload(ref_payload, expected_project_id)
        if parse_err is not None or ref_root is None:
            _record_error(errors, parse_err or 'runtime_ref_invalid')
            status = 'conflict' if parse_err == 'runtime_ref_conflict' else 'invalid'
            return None, status

        if env_runtime_home is not None:
            if not _same_declared_runtime_target(
                ref_root,
                env_runtime_home,
                expected_project_id,
                ccb_dir,
            ):
                _record_error(errors, 'runtime_ref_conflict')
                return None, 'conflict'

        return _validate_referenced_runtime_root(
            ref_root,
            project_root=project_root,
            ccb_dir=ccb_dir,
            expected_project_id=expected_project_id,
            errors=errors,
        )

    # No runtime-root-ref.json present: check if env or WSL implies a relocated root on disk.
    return _check_implicit_relocated_runtime(
        project_root=project_root,
        ccb_dir=ccb_dir,
        expected_project_id=expected_project_id,
        env_runtime_home=env_runtime_home,
        errors=errors,
    )


def _parse_runtime_ref_payload(
    payload: dict[str, Any],
    expected_project_id: str,
) -> tuple[Path | None, str | None]:
    schema_version = payload.get('schema_version')
    if schema_version is not None and (isinstance(schema_version, bool) or schema_version != 1):
        return None, 'runtime_ref_invalid'
    record_type = payload.get('record_type')
    if not isinstance(record_type, str) or record_type.strip() != path_helpers.RUNTIME_ROOT_REF_RECORD_TYPE:
        return None, 'runtime_ref_invalid'
    recorded_project_id = payload.get('project_id')
    if not isinstance(recorded_project_id, str) or not recorded_project_id.strip():
        return None, 'runtime_ref_invalid'
    raw_root = payload.get('runtime_state_root')
    if not isinstance(raw_root, str) or not raw_root.strip() or '\x00' in raw_root:
        return None, 'runtime_ref_invalid'
    try:
        candidate = Path(raw_root.strip()).expanduser()
    except Exception:
        return None, 'runtime_ref_invalid'
    if not candidate.is_absolute() or '..' in candidate.parts:
        return None, 'runtime_ref_invalid'
    if recorded_project_id.strip() != expected_project_id:
        return None, 'runtime_ref_conflict'
    return candidate, None


def _validate_referenced_runtime_root(
    ref_root: Path,
    *,
    project_root: Path,
    ccb_dir: Path,
    expected_project_id: str,
    errors: dict[str, int],
) -> tuple[Path | None, str]:
    # Reject a direct symlink target immediately before any overlap or base check.
    direct_state = _lstat_kind(ref_root)
    if direct_state == 'symlink':
        _record_error(errors, 'runtime_root_symlink')
        return None, 'unsafe'

    # Handle overlap where runtime-root-ref points directly at .ccb itself (same physical dir).
    if direct_state == 'dir' and _same_existing_dir(ref_root, ccb_dir):
        marker_err = _validate_optional_overlap_marker(
            ccb_dir,
            project_root=project_root,
            ccb_dir=ccb_dir,
            expected_project_id=expected_project_id,
        )
        if marker_err is not None:
            _record_error(errors, marker_err)
            return None, _status_for_marker_error(marker_err)
        return None, 'overlap'

    verified_root, base_err = _resolve_under_allowed_runtime_bases(ref_root, expected_project_id)
    if base_err is not None or verified_root is None:
        code = base_err or 'runtime_root_unsafe'
        if code == 'runtime_root_unsafe' and direct_state == 'dir':
            try:
                resolved_ref = ref_root.resolve(strict=True)
            except (RuntimeError, OSError):
                resolved_ref = None
            if resolved_ref is not None and _is_strictly_within(resolved_ref, ccb_dir):
                _record_error(errors, 'runtime_root_overlap')
                return None, 'overlap'
        _record_error(errors, code)
        return None, _status_for_runtime_root_error(code)
    if _same_existing_dir(verified_root, ccb_dir):
        marker_err = _validate_optional_overlap_marker(
            verified_root,
            project_root=project_root,
            ccb_dir=ccb_dir,
            expected_project_id=expected_project_id,
        )
        if marker_err is not None:
            _record_error(errors, marker_err)
            return None, _status_for_marker_error(marker_err)
        return None, 'overlap'

    if _is_strictly_within(verified_root, ccb_dir):
        _record_error(errors, 'runtime_root_overlap')
        return None, 'overlap'
    if _is_strictly_within(ccb_dir, verified_root) or _is_dangerous_root(verified_root):
        _record_error(errors, 'runtime_root_unsafe')
        return None, 'unsafe'

    marker_err = _validate_runtime_marker(
        verified_root,
        project_root=project_root,
        ccb_dir=ccb_dir,
        expected_project_id=expected_project_id,
    )
    if marker_err is not None:
        _record_error(errors, marker_err)
        return None, _status_for_marker_error(marker_err)

    return verified_root, 'ok'


def _check_implicit_relocated_runtime(
    *,
    project_root: Path,
    ccb_dir: Path,
    expected_project_id: str,
    env_runtime_home: Path | None,
    errors: dict[str, int],
) -> tuple[Path | None, str]:
    specs: list[tuple[Path, tuple[str, ...]]] = []
    if env_runtime_home is not None:
        specs.append((env_runtime_home, ()))
    elif path_helpers.socket_filesystem_hint(ccb_dir) == 'wsl_drvfs':
        for base_root, sub_parts in _allowed_runtime_base_specs():
            full_base = base_root.joinpath(*sub_parts)
            if path_helpers.pathname_runtime_state_supported(full_base):
                specs.append((base_root, sub_parts))
    else:
        return None, 'in_project'

    for base_root, sub_parts in specs:
        base_kind = _lstat_kind(base_root)
        if base_kind == 'missing':
            continue
        if base_kind == 'symlink':
            _record_error(errors, 'runtime_root_symlink')
            return None, 'unsafe'
        if base_kind != 'dir':
            _record_error(errors, 'runtime_root_invalid')
            return None, 'invalid'

        try:
            canonical_base = base_root.resolve(strict=True)
        except (RuntimeError, OSError):
            _record_error(errors, 'runtime_root_unreadable')
            return None, 'invalid'

        candidate, err = _check_no_symlink_components(
            canonical_base,
            (*sub_parts, expected_project_id),
            expect_dir=True,
        )
        if err == 'missing':
            continue
        if err == 'symlink':
            _record_error(errors, 'runtime_root_symlink')
            return None, 'unsafe'
        if err == 'unreadable':
            _record_error(errors, 'runtime_root_unreadable')
            return None, 'invalid'
        if err is not None or candidate is None:
            _record_error(errors, 'runtime_root_invalid')
            return None, 'invalid'

        if _same_existing_dir(candidate, ccb_dir):
            return None, 'overlap'
        if _is_strictly_within(candidate, ccb_dir):
            _record_error(errors, 'runtime_root_overlap')
            return None, 'overlap'
        if _is_strictly_within(ccb_dir, candidate) or _is_dangerous_root(candidate):
            _record_error(errors, 'runtime_root_unsafe')
            return None, 'unsafe'

        # A relocated runtime root exists on disk without an anchor ref: verify marker and fail closed.
        marker_err = _validate_runtime_marker(
            candidate,
            project_root=project_root,
            ccb_dir=ccb_dir,
            expected_project_id=expected_project_id,
        )
        if marker_err is not None and marker_err != 'runtime_marker_missing':
            _record_error(errors, marker_err)
            return None, _status_for_marker_error(marker_err)
        _record_error(errors, 'runtime_ref_missing')
        if marker_err == 'runtime_marker_missing':
            _record_error(errors, 'runtime_marker_missing')
        return None, 'missing'

    return None, 'in_project'


def _allowed_runtime_base_specs() -> tuple[tuple[Path, tuple[str, ...]], ...]:
    env_runtime_home = _absolute_env_path('CCB_RUNTIME_STATE_HOME')
    xdg_state_home = _absolute_env_path('XDG_STATE_HOME')
    specs: list[tuple[Path, tuple[str, ...]]] = []

    def _add(base_root: Path, sub_parts: tuple[str, ...]) -> None:
        item = (base_root, sub_parts)
        if item not in specs:
            specs.append(item)

    for candidate in path_helpers.runtime_state_root_candidates():
        if env_runtime_home is not None and candidate == env_runtime_home:
            _add(env_runtime_home, ())
        elif (
            xdg_state_home is not None
            and candidate == xdg_state_home / 'ccb' / 'projects'
        ):
            _add(xdg_state_home, ('ccb', 'projects'))
        elif len(candidate.parts) >= 4 and candidate.parts[-4:] == ('.local', 'state', 'ccb', 'projects'):
            _add(candidate.parents[3], ('.local', 'state', 'ccb', 'projects'))
        else:
            _add(candidate, ())

    try:
        process_home = Path.home().expanduser()
    except Exception:
        process_home = None
    if process_home is not None and process_home.is_absolute():
        _add(process_home, ('.local', 'state', 'ccb', 'projects'))

    return tuple(specs)


def _resolve_under_allowed_runtime_bases(
    ref_root: Path,
    expected_project_id: str,
) -> tuple[Path | None, str | None]:
    normalized_ref = _lexical_normpath(ref_root)
    matched_missing = False

    for base_root, sub_parts in _allowed_runtime_base_specs():
        logical_expected = _lexical_normpath(
            base_root.joinpath(*sub_parts, expected_project_id)
        )
        base_kind = _lstat_kind(base_root)

        if base_kind == 'missing':
            if normalized_ref == logical_expected:
                matched_missing = True
            continue
        if base_kind == 'symlink':
            if normalized_ref == logical_expected:
                return None, 'runtime_root_symlink'
            continue
        if base_kind != 'dir':
            if normalized_ref == logical_expected:
                return None, 'runtime_root_invalid'
            continue

        try:
            canonical_base = base_root.resolve(strict=True)
        except (RuntimeError, OSError):
            if normalized_ref == logical_expected:
                return None, 'runtime_root_unreadable'
            continue

        canonical_expected = _lexical_normpath(
            canonical_base.joinpath(*sub_parts, expected_project_id)
        )
        if normalized_ref not in {logical_expected, canonical_expected}:
            continue

        verified, err = _check_no_symlink_components(
            canonical_base,
            (*sub_parts, expected_project_id),
            expect_dir=True,
        )
        if err is None and verified is not None:
            return verified, None
        if err == 'symlink':
            return None, 'runtime_root_symlink'
        if err == 'missing':
            return None, 'runtime_root_missing'
        if err == 'unreadable':
            return None, 'runtime_root_unreadable'
        return None, 'runtime_root_invalid'

    if matched_missing:
        return None, 'runtime_root_missing'
    return None, 'runtime_root_unsafe'


def _validate_runtime_marker(
    runtime_root: Path,
    *,
    project_root: Path,
    ccb_dir: Path,
    expected_project_id: str,
) -> str | None:
    marker_path = runtime_root / path_helpers.RUNTIME_ROOT_MARKER_FILENAME
    payload, err = _safe_read_json_file(marker_path)
    if err == 'missing':
        return 'runtime_marker_missing'
    if err == 'symlink':
        return 'runtime_marker_symlink'
    if err == 'unreadable':
        return 'runtime_marker_unreadable'
    if err is not None or payload is None:
        return 'runtime_marker_invalid'
    return _check_runtime_marker_payload(
        payload,
        runtime_root=runtime_root,
        project_root=project_root,
        ccb_dir=ccb_dir,
        expected_project_id=expected_project_id,
    )


def _validate_optional_overlap_marker(
    overlap_root: Path,
    *,
    project_root: Path,
    ccb_dir: Path,
    expected_project_id: str,
) -> str | None:
    marker_path = overlap_root / path_helpers.RUNTIME_ROOT_MARKER_FILENAME
    payload, err = _safe_read_json_file(marker_path)
    if err == 'missing':
        return None
    if err == 'symlink':
        return 'runtime_marker_symlink'
    if err == 'unreadable':
        return 'runtime_marker_unreadable'
    if err is not None or payload is None:
        return 'runtime_marker_invalid'
    return _check_runtime_marker_payload(
        payload,
        runtime_root=overlap_root,
        project_root=project_root,
        ccb_dir=ccb_dir,
        expected_project_id=expected_project_id,
    )


def _check_runtime_marker_payload(
    payload: dict[str, Any],
    *,
    runtime_root: Path,
    project_root: Path,
    ccb_dir: Path,
    expected_project_id: str,
) -> str | None:
    schema_version = payload.get('schema_version')
    if schema_version is not None and (isinstance(schema_version, bool) or schema_version != 1):
        return 'runtime_marker_invalid'
    record_type = payload.get('record_type')
    if not isinstance(record_type, str) or record_type.strip() != path_helpers.RUNTIME_ROOT_RECORD_TYPE:
        return 'runtime_marker_invalid'

    recorded_id = payload.get('project_id')
    recorded_project_root = _parse_marker_abs_path(payload.get('project_root'))
    recorded_anchor = _parse_marker_abs_path(payload.get('anchor_path'))
    recorded_runtime_root = _parse_marker_abs_path(payload.get('runtime_root_path'))
    if (
        not isinstance(recorded_id, str)
        or not recorded_id.strip()
        or recorded_project_root is None
        or recorded_anchor is None
        or recorded_runtime_root is None
    ):
        return 'runtime_marker_invalid'

    if recorded_anchor.name != CCB_DIRNAME or recorded_anchor != recorded_project_root / CCB_DIRNAME:
        return 'runtime_marker_invalid'

    if recorded_id.strip() != expected_project_id:
        return 'runtime_marker_conflict'
    if not _matches_canonical_dir(recorded_project_root, project_root):
        return 'runtime_marker_conflict'
    if not _matches_canonical_dir(recorded_anchor, ccb_dir):
        return 'runtime_marker_conflict'
    if not _matches_canonical_dir(recorded_runtime_root, runtime_root):
        return 'runtime_marker_conflict'
    return None


def _parse_marker_abs_path(raw: object) -> Path | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or '\x00' in text:
        return None
    try:
        path = Path(text).expanduser()
    except Exception:
        return None
    if not path.is_absolute() or '..' in path.parts:
        return None
    return path


def _matches_canonical_dir(candidate: Path, expected: Path) -> bool:
    if _lexical_normpath(candidate) == _lexical_normpath(expected):
        return True
    try:
        resolved = candidate.resolve(strict=True)
    except (RuntimeError, OSError):
        return False
    return resolved == expected or _same_existing_dir(resolved, expected)


def _same_declared_runtime_target(
    ref_root: Path,
    env_runtime_home: Path,
    expected_project_id: str,
    ccb_dir: Path,
) -> bool:
    expected_env_root = env_runtime_home / expected_project_id
    normalized_ref = _lexical_normpath(ref_root)
    if normalized_ref == _lexical_normpath(expected_env_root):
        return True
    if _lstat_kind(env_runtime_home) == 'dir':
        try:
            canonical_env_root = env_runtime_home.resolve(strict=True) / expected_project_id
        except (RuntimeError, OSError):
            canonical_env_root = None
        if canonical_env_root is not None and normalized_ref == _lexical_normpath(canonical_env_root):
            return True
    if _lstat_kind(ref_root) == 'dir' and _lstat_kind(expected_env_root) == 'dir':
        return _same_existing_dir(ref_root, expected_env_root)
    if _lstat_kind(ref_root) == 'dir' and _same_existing_dir(ref_root, ccb_dir):
        return _lstat_kind(expected_env_root) == 'dir' and _same_existing_dir(expected_env_root, ccb_dir)
    return False


def _status_for_runtime_root_error(code: str) -> str:
    if code == 'runtime_root_missing':
        return 'missing'
    if code in {'runtime_root_symlink', 'runtime_root_unsafe'}:
        return 'unsafe'
    return 'invalid'


def _status_for_marker_error(code: str) -> str:
    if code == 'runtime_marker_missing':
        return 'missing'
    if code == 'runtime_marker_symlink':
        return 'unsafe'
    if code == 'runtime_marker_conflict':
        return 'conflict'
    return 'invalid'


def _check_no_symlink_components(
    base: Path,
    relative_parts: tuple[str, ...],
    *,
    expect_dir: bool,
) -> tuple[Path | None, str | None]:
    current = base
    last_index = len(relative_parts) - 1
    for index, part in enumerate(relative_parts):
        if not part or part in {'.', '..'} or '\x00' in part:
            return None, 'unsafe'
        current = current / part
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            return None, 'missing'
        except NotADirectoryError:
            return None, 'not_dir'
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return None, 'symlink'
            return None, 'unreadable'
        if stat.S_ISLNK(st.st_mode):
            return None, 'symlink'
        if (index < last_index or expect_dir) and not stat.S_ISDIR(st.st_mode):
            return None, 'not_dir'
    return current, None


def _safe_read_json_file(
    path: Path,
    *,
    max_bytes: int = _MAX_METADATA_BYTES,
) -> tuple[dict[str, Any] | None, str | None]:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, 'missing'
    except NotADirectoryError:
        return None, 'missing'
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, 'symlink'
        return None, 'unreadable'

    if stat.S_ISLNK(st.st_mode):
        return None, 'symlink'
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        return None, 'not_regular'
    if st.st_size > max_bytes:
        return None, 'corrupt'

    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    flags |= getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None, 'missing'
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, 'symlink'
        return None, 'unreadable'

    try:
        with os.fdopen(fd, 'rb') as handle:
            fst = os.fstat(handle.fileno())
            if not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1 or not os.path.samestat(st, fst):
                return None, 'not_regular'
            raw = handle.read(max_bytes + 1)
    except OSError:
        return None, 'unreadable'

    if len(raw) > max_bytes:
        return None, 'corrupt'
    try:
        data = json.loads(raw.decode('utf-8'))
    except (ValueError, RecursionError):
        return None, 'corrupt'
    if not isinstance(data, dict):
        return None, 'corrupt'
    return data, None


def _lstat_kind(path: Path) -> str:
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return 'missing'
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return 'symlink'
        return 'unreadable'
    if stat.S_ISLNK(st.st_mode):
        return 'symlink'
    if stat.S_ISDIR(st.st_mode):
        return 'dir'
    return 'other'


def _same_existing_dir(left: Path, right: Path) -> bool:
    try:
        left_st = os.lstat(left)
        right_st = os.lstat(right)
    except OSError:
        return False
    if not (stat.S_ISDIR(left_st.st_mode) and stat.S_ISDIR(right_st.st_mode)):
        return False
    return os.path.samestat(left_st, right_st)


def _is_strictly_within(path: Path, parent: Path) -> bool:
    try:
        relative = path.relative_to(parent)
    except ValueError:
        return False
    return bool(relative.parts)


def _absolute_env_path(env_name: str) -> Path | None:
    raw = str(os.environ.get(env_name) or '').strip()
    if not raw or '\x00' in raw:
        return None
    try:
        candidate = Path(raw).expanduser()
    except Exception:
        return None
    if not candidate.is_absolute() or '..' in candidate.parts:
        return None
    return candidate


def _lexical_normpath(path: Path) -> str:
    return os.path.normpath(str(path))


def _record_error(errors: dict[str, int], reason: str) -> None:
    errors[reason] = errors.get(reason, 0) + 1


__all__ = [
    'DISCOVERY_ERROR_CODES',
    'ResourceProject',
    'resolve_project',
]
