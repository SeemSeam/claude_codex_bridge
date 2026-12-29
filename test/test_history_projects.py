from __future__ import annotations

import json
import os
from pathlib import Path

from cli.services.history_projects import EPHEMERAL_TOKEN_SOURCE, resolve_history_project_catalog
from project.identity_store import PROJECT_IDENTITY_FILENAME, ensure_project_identity, load_project_identity


def _make_project(parent: Path, name: str, *, trusted: bool = True) -> Path:
    root = parent / name
    (root / '.ccb').mkdir(parents=True)
    if trusted:
        ensure_project_identity(root)
    return root


def _catalog(root: Path, *, token_injected: bool = False, token_source: str = EPHEMERAL_TOKEN_SOURCE):
    return resolve_history_project_catalog(
        project_root=root, bound_root=root.lstat(), environ=os.environ,
        token_injected=token_injected, token_source=token_source,
    )


def test_memory_project_catalog_bounds_opt_in_and_keeps_paths_out(tmp_path: Path, monkeypatch) -> None:
    current = _make_project(tmp_path, 'current')
    other = _make_project(tmp_path, 'other')
    monkeypatch.setenv('CCB_HISTORY_PROJECTS', os.pathsep.join((str(other), str(tmp_path / 'missing'))))
    for catalog in (_catalog(current, token_injected=True), _catalog(current, token_source='environment')):
        assert catalog.entries() == [{'key': 'current', 'label': 'current'}]
    catalog = _catalog(current)
    assert catalog.entries() == [{'key': 'current', 'label': 'current'}, {'key': 'p1', 'label': 'other'}]
    assert catalog.excluded_count == 1
    assert str(tmp_path) not in json.dumps(catalog.entries())
    assert catalog.resolve('p1').project_root == other


def test_history_projects_exclude_current_id_conflict_and_runtime_collisions(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import cli.services.history_projects as hp

    current = _make_project(tmp_path, 'current-repo')
    same_id = _make_project(tmp_path, 'same-id-repo')
    first_rt = _make_project(tmp_path, 'rt-one')
    second_rt = _make_project(tmp_path, 'rt-two')

    # Give same_id the same project_id as current while bound to its own root.
    id_path = same_id / '.ccb' / PROJECT_IDENTITY_FILENAME
    id_doc = json.loads(id_path.read_text(encoding='utf-8'))
    id_doc['project_id'] = load_project_identity(current).project_id
    id_path.write_text(json.dumps(id_doc), encoding='utf-8')

    # Simulate two opt-in projects resolving to the same effective runtime directory.
    shared_runtime = (99999, 424242)
    real_runtime_identity = hp._runtime_identity
    first_resolved, second_resolved = first_rt.resolve(), second_rt.resolve()

    def fake_runtime_identity(project):
        if project.project_root in {first_resolved, second_resolved}:
            return shared_runtime
        return real_runtime_identity(project)

    monkeypatch.setattr(hp, '_runtime_identity', fake_runtime_identity)
    monkeypatch.setenv('CCB_HISTORY_PROJECTS', os.pathsep.join([str(same_id), str(first_rt), str(second_rt)]))
    catalog = _catalog(current)
    assert catalog.entries() == [
        {'key': 'current', 'label': 'current-repo'},
        {'key': 'p1', 'label': 'rt-one'},
    ]
    assert catalog.excluded_count == 2
