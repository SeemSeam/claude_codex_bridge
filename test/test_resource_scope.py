import shutil

import pytest

from project.identity_store import PROJECT_IDENTITY_FILENAME, ensure_project_identity
from resource_usage.scope import MAX_PROJECTS, resolve_projects


def test_explicit_scope_keeps_first_position_without_implicit_project(tmp_path):
    (tmp_path / '.ccb').mkdir()
    (tmp_path / 'A' / '.ccb').mkdir(parents=True)
    (tmp_path / 'B' / '.ccb').mkdir(parents=True)
    (tmp_path / 'alias').symlink_to(tmp_path / 'A', target_is_directory=True)
    result = resolve_projects(tmp_path, ['alias', 'A', 'private-missing', 'B'])
    assert list(result.projects) == ['project_1', 'project_4']
    assert result.projects['project_1'].project_root == (tmp_path / 'A').resolve()
    assert result.errors_by_reason == {'invalid_project_path': 1}
    assert not resolve_projects(tmp_path, []).projects
    assert not any((tmp_path / 'A' / '.ccb').iterdir())


def test_duplicate_identity_excludes_both_even_when_first_is_trusted(tmp_path):
    a, b = tmp_path / 'a', tmp_path / 'b'
    for root in (a, b):
        (root / '.ccb').mkdir(parents=True)
    ensure_project_identity(a)
    shutil.copyfile(a / '.ccb' / PROJECT_IDENTITY_FILENAME, b / '.ccb' / PROJECT_IDENTITY_FILENAME)
    for paths in ([a, b, a], [b, a]):
        result = resolve_projects(tmp_path, paths)
        assert not result.projects
        assert result.errors_by_reason == {'identity_conflict': 2}


def test_invalid_explicit_inputs_never_fall_back_to_cwd(tmp_path):
    (tmp_path / '.ccb').mkdir()
    result = resolve_projects(tmp_path, [None, '', 'a\0b'])
    assert result.projects == {}
    assert result.errors_by_reason == {'invalid_project_path': 3}
    with pytest.raises(ValueError, match='too_many_projects'):
        resolve_projects(tmp_path, (None for _ in range(MAX_PROJECTS + 1)))
