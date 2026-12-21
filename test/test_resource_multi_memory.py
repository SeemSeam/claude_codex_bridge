from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path

import pytest

from project.identity_store import (
    PROJECT_IDENTITY_FILENAME,
    PROJECT_IDENTITY_RECORD_TYPE,
    PROJECT_IDENTITY_SCHEMA_VERSION,
)
from resource_usage import memory
from resource_usage.discovery import ResourceProject
from resource_usage.process_roots import Root
from resource_usage.process_source import Memory, ProcessInfo
from resource_usage.scope import ProjectScope, resolve_projects
import storage.path_helpers as path_helpers


class Processes:
    platform = 'linux'

    def __init__(self, table: dict[int, tuple[int, str]] | None = None):
        self.processes: dict[int, tuple[int, str]] = dict(
            table
            if table is not None
            else {
                10: (1, 'node'),
                11: (10, 'codex'),
                12: (11, 'private-tool'),
                20: (1, 'bun'),
                21: (20, 'private-tool'),
                30: (1, 'python3'),
                40: (1, 'ccb-mobile-host'),
                41: (40, 'python3'),
                50: (1, 'codex'),
            }
        )
        self.sampled: list[int] = []

    def info(self, pid: int) -> ProcessInfo:
        if pid not in self.processes:
            raise ProcessLookupError(f'/proc/{pid}/secret')
        ppid, name = self.processes[pid]
        return ProcessInfo(pid, ppid, pid, float(pid), name)

    def children(self, pid: int) -> list[int]:
        return [p for p, (parent, _) in self.processes.items() if parent == pid]

    def memory(self, pid: int) -> Memory:
        self.sampled.append(pid)
        if self.platform == 'macos':
            return Memory(rss_bytes=pid * 10, footprint_bytes=pid * 4)
        return Memory(rss_bytes=pid * 10, pss_bytes=pid * 3, swap_pss_bytes=pid)


def _project(
    tmp_path: Path,
    name: str,
    project_id: str | None,
    *,
    trusted: bool = True,
    errors: dict[str, int] | None = None,
) -> ResourceProject:
    root = tmp_path / name
    return ResourceProject(
        project_root=root,
        ccb_dir=root / '.ccb',
        roots=(),
        errors_by_reason=dict(errors or {}),
        trusted=trusted,
        source='explicit',
        project_id=project_id,
        project_slug=f'{name}-slug',
    )


def _roots_by_project(monkeypatch: pytest.MonkeyPatch, mapping: dict[Path, list[Root]]) -> None:
    monkeypatch.setattr(
        memory,
        'collect_roots',
        lambda project, errors, *, registry: list(mapping.get(project.project_root, ())),
    )


def _write_identity(project_root: Path, *, project_id: str, project_slug: str) -> None:
    project_root.mkdir(parents=True, exist_ok=True)
    ccb_dir = project_root / '.ccb'
    ccb_dir.mkdir(parents=True, exist_ok=True)
    (ccb_dir / PROJECT_IDENTITY_FILENAME).write_text(
        json.dumps(
            {
                'schema_version': PROJECT_IDENTITY_SCHEMA_VERSION,
                'record_type': PROJECT_IDENTITY_RECORD_TYPE,
                'project_id': project_id,
                'project_slug': project_slug,
                'created_at': '2026-12-01T00:00:00Z',
                'bound_root': str(project_root.resolve()),
                'binding_epoch': 1,
                'identity_origin': 'new-random',
                'last_bound_at': '2026-12-01T00:00:00Z',
                'legacy_project_ids': [],
            }
        ),
        encoding='utf-8',
    )


@pytest.mark.parametrize('system', ['linux', 'macos'])
def test_same_named_agents_kept_separate_and_shared_host_sampled_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    system: str,
) -> None:
    p1 = _project(tmp_path, 'secret-alpha', 'a' * 64)
    p2 = _project(tmp_path, 'secret-beta', 'b' * 64)
    shared_root = Root(40, 'shared', 100)
    _roots_by_project(
        monkeypatch,
        {
            p1.project_root: [
                Root(10, 'provider', 100, 'worker', 'codex'),
                Root(30, 'core', 100),
                shared_root,
            ],
            p2.project_root: [
                Root(20, 'provider', 100, 'worker', 'codex'),
                shared_root,
            ],
        },
    )
    source = Processes()
    source.platform = system
    scope = ProjectScope({'project_1': p1, 'project_2': p2}, {})

    report = memory.scan_memory_many(scope, source=source)

    assert report['schema_version'] == 2
    assert report['report'] == 'resources'
    assert report['scope'] == 'projects'
    assert report['platform'] == system
    assert report['coverage'] == 'complete'
    assert report['errors_by_reason'] == {}
    assert 'by_agent' not in report
    assert 'global' not in report['by_project']
    assert list(report['by_project']) == ['project_1', 'project_2', 'shared']

    # Every PID—including the shared mobile host claimed by both projects—is sampled once.
    assert sorted(source.sampled) == [10, 11, 12, 20, 21, 30, 40, 41]
    assert len(source.sampled) == len(set(source.sampled)) == 8

    assert report['process_count'] == 8
    assert report['rss_bytes'] == 1850
    assert report['pss_bytes'] == (555 if system == 'linux' else None)
    assert report['swap_pss_bytes'] == (185 if system == 'linux' else None)
    assert report['footprint_bytes'] == (740 if system == 'macos' else None)

    b1 = report['by_project']['project_1']
    b2 = report['by_project']['project_2']
    bs = report['by_project']['shared']
    assert b1['process_count'] == 4 and b1['rss_bytes'] == 630
    assert b1['by_agent']['worker']['process_count'] == 3
    assert b1['by_agent']['worker']['rss_bytes'] == 330
    assert b1['by_provider']['codex'] == b1['by_agent']['worker']
    assert b1['by_role']['core']['rss_bytes'] == 300
    assert b1['by_role']['helper']['rss_bytes'] == 110

    assert b2['process_count'] == 2 and b2['rss_bytes'] == 410
    assert b2['by_agent']['worker']['process_count'] == 2
    assert b2['by_agent']['worker']['rss_bytes'] == 410
    assert b2['by_provider']['codex'] == b2['by_agent']['worker']

    assert bs['process_count'] == 2 and bs['rss_bytes'] == 810
    assert bs == report['by_role']['shared']
    assert report['by_provider']['codex']['rss_bytes'] == 740
    assert sum(bucket['rss_bytes'] for bucket in report['by_project'].values()) == report['rss_bytes']

    dumped = json.dumps(report)
    for forbidden in ('private-tool', 'secret-alpha', 'secret-beta', str(tmp_path), 'a' * 64, 'b' * 64):
        assert forbidden not in dumped


def test_single_project_shared_host_maps_to_shared_and_omits_when_absent(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    p1 = _project(tmp_path, 'proj-a', 'a' * 64)
    p2 = _project(tmp_path, 'proj-b', 'b' * 64)
    scope = ProjectScope({'project_1': p1, 'project_2': p2}, {})

    _roots_by_project(
        monkeypatch,
        {
            p1.project_root: [Root(30, 'core', 100), Root(40, 'shared', 100)],
            p2.project_root: [Root(20, 'provider', 100, 'worker', 'omp')],
        },
    )
    source = Processes()
    with_shared = memory.scan_memory_many(scope, source=source)
    assert sorted(source.sampled) == [20, 21, 30, 40, 41]
    assert list(with_shared['by_project']) == ['project_1', 'project_2', 'shared']
    assert with_shared['by_project']['project_1']['process_count'] == 1
    assert with_shared['by_project']['project_1']['rss_bytes'] == 300
    assert with_shared['by_project']['shared']['process_count'] == 2
    assert with_shared['by_project']['shared']['rss_bytes'] == 810
    assert with_shared['by_role']['shared'] == with_shared['by_project']['shared']

    _roots_by_project(
        monkeypatch,
        {
            p1.project_root: [Root(30, 'core', 100)],
            p2.project_root: [Root(20, 'provider', 100, 'worker', 'omp')],
        },
    )
    without_shared = memory.scan_memory_many(scope, source=Processes())
    assert 'shared' not in without_shared['by_project']
    assert 'global' not in without_shared['by_project']
    assert list(without_shared['by_project']) == ['project_1', 'project_2']


@pytest.mark.parametrize(
    ('claim_a', 'claim_b', 'expect_both_unknown'),
    [
        (Root(10, 'provider', 100, 'worker', 'codex'), Root(10, 'core', 100), True),
        (Root(10, 'provider', 100, 'worker', 'codex'), Root(10, 'helper', 100, 'worker', 'codex'), True),
        (Root(10, 'shared', 100), Root(10, 'core', 100), False),
    ],
)
def test_cross_project_claim_conflict_is_unattributed_and_order_independent(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    claim_a: Root,
    claim_b: Root,
    expect_both_unknown: bool,
) -> None:
    p1 = _project(tmp_path, 'proj-a', 'a' * 64)
    p2 = _project(tmp_path, 'proj-b', 'b' * 64)
    _roots_by_project(monkeypatch, {p1.project_root: [claim_a], p2.project_root: [claim_b]})
    table = {10: (1, 'python3'), 11: (10, 'codex'), 12: (11, 'private-tool')}

    for ordered in ((p1, p2), (p2, p1)):
        source = Processes(table)
        scope = ProjectScope({'project_1': ordered[0], 'project_2': ordered[1]}, {})
        report = memory.scan_memory_many(scope, source=source)

        assert sorted(source.sampled) == [10, 11, 12]
        assert len(source.sampled) == 3
        assert report['coverage'] == 'partial'
        assert report['errors_by_reason'] == {'conflicting_owners': 1}
        assert report['process_count'] == 3 and report['rss_bytes'] == 330
        assert report['by_provider'] == {}
        assert list(report['by_role']) == ['unattributed']
        assert report['by_role']['unattributed']['process_count'] == 3
        assert report['by_role']['unattributed']['rss_bytes'] == 330
        assert 'shared' not in report['by_project']

        counts = {k: v['process_count'] for k, v in report['by_project'].items()}
        if expect_both_unknown:
            assert counts == {'project_1': None, 'project_2': None}
        else:
            core_key = 'project_2' if ordered[0] is p1 else 'project_1'
            shared_claimer = 'project_1' if ordered[0] is p1 else 'project_2'
            assert counts[core_key] is None
            assert counts[shared_claimer] == 0


def test_cross_project_nested_tree_and_stale_overlap_independent_of_order(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    p1 = _project(tmp_path, 'proj-a', 'a' * 64)
    p2 = _project(tmp_path, 'proj-b', 'b' * 64)

    # Explicit nested claim across projects: child 11 is visited BEFORE parent 10 in reversed order.
    _roots_by_project(
        monkeypatch,
        {
            p1.project_root: [Root(10, 'provider', 100, 'launcher', 'codex')],
            p2.project_root: [Root(11, 'provider', 100, 'nested', 'codex')],
        },
    )
    for ordered in ((p1, p2), (p2, p1)):
        source = Processes({10: (1, 'node'), 11: (10, 'codex'), 12: (11, 'private-tool')})
        scope = ProjectScope({'project_1': ordered[0], 'project_2': ordered[1]}, {})
        report = memory.scan_memory_many(scope, source=source)

        assert sorted(source.sampled) == [10, 11, 12]
        assert len(source.sampled) == 3
        assert report['coverage'] == 'complete'
        assert report['errors_by_reason'] == {}
        launcher_key = 'project_1' if ordered[0] is p1 else 'project_2'
        nested_key = 'project_2' if ordered[0] is p1 else 'project_1'
        assert report['by_project'][launcher_key]['process_count'] == 1
        assert report['by_project'][launcher_key]['rss_bytes'] == 100
        assert report['by_project'][launcher_key]['by_agent']['launcher']['rss_bytes'] == 100
        assert report['by_project'][nested_key]['process_count'] == 2
        assert report['by_project'][nested_key]['rss_bytes'] == 230
        assert report['by_project'][nested_key]['by_agent']['nested']['rss_bytes'] == 230

    # Stale explicit claim in p2 on p1's live child 11 must not steal or hide child 11 in either order.
    _roots_by_project(
        monkeypatch,
        {
            p1.project_root: [Root(10, 'provider', 100, 'worker', 'codex')],
            p2.project_root: [Root(11, 'provider', 5, 'old', 'codex')],
        },
    )
    for ordered in ((p1, p2), (p2, p1)):
        source = Processes({10: (1, 'node'), 11: (10, 'private-tool')})
        scope = ProjectScope({'project_1': ordered[0], 'project_2': ordered[1]}, {})
        report = memory.scan_memory_many(scope, source=source)

        assert sorted(source.sampled) == [10, 11]
        assert len(source.sampled) == 2
        assert report['coverage'] == 'partial'
        assert report['errors_by_reason'] == {'stale_runtime': 1}
        live_key = 'project_1' if ordered[0] is p1 else 'project_2'
        stale_key = 'project_2' if ordered[0] is p1 else 'project_1'
        assert report['by_project'][live_key]['process_count'] == 2
        assert report['by_project'][live_key]['rss_bytes'] == 210
        assert report['by_project'][stale_key]['process_count'] is None
        assert report['by_project'][stale_key]['rss_bytes'] is None
        assert report['by_project'][live_key]['coverage'] == 'complete'
        assert report['by_project'][stale_key]['coverage'] == 'partial'
        assert report['by_project'][stale_key]['errors_by_reason'] == {'stale_runtime': 1}


def test_missing_process_once_and_metric_failures_stay_local(monkeypatch, tmp_path):
    a = _project(tmp_path, 'a', 'a' * 64)
    b = _project(tmp_path, 'b', 'b' * 64)
    scope = ProjectScope({'project_1': a, 'project_2': b}, {})
    gone = Root(99, 'provider', 100, 'worker', 'omp')
    _roots_by_project(monkeypatch, {
        a.project_root: [gone, Root(99, 'helper', 100, 'worker', 'omp'), Root(30, 'core', 100)],
        b.project_root: [gone, Root(50, 'provider', 100, 'worker', 'codex')],
    })

    class Partial(Processes):
        def memory(self, pid):
            if pid == 30:
                return Memory(rss_bytes=12, pss_bytes=4)
            return super().memory(pid)

    report = memory.scan_memory_many(scope, source=Partial())
    assert report['errors_by_reason'] == {'process_gone': 1, 'swap_pss_unavailable': 1}
    assert report['by_project']['project_1']['errors_by_reason'] == report['errors_by_reason']
    assert report['by_project']['project_1']['swap_pss_bytes'] is None
    assert report['by_project']['project_2']['errors_by_reason'] == {'process_gone': 1}
    assert report['by_project']['project_2']['swap_pss_bytes'] == 50
    monkeypatch.setattr(memory, '_MAX_PROCESSES', 2)
    limited = memory.scan_memory_many(scope, source=Processes())['by_project']
    assert limited['project_1']['errors_by_reason'] == {'process_gone': 1}
    assert limited['project_2']['errors_by_reason'] == {'process_gone': 1, 'process_limit': 1}
    assert limited['project_2']['process_count'] is None


def test_intra_project_conflict_isolated_from_healthy_project_both_orders(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    p1 = _project(tmp_path, 'proj-a', 'a' * 64)
    p2 = _project(tmp_path, 'proj-b', 'b' * 64)
    records_p1 = [
        Root(10, 'provider', 100, 'a', 'codex'),
        Root(10, 'provider', 100, 'b', 'codex'),
    ]
    for claim_order in (records_p1, list(reversed(records_p1))):
        _roots_by_project(
            monkeypatch,
            {
                p1.project_root: claim_order,
                p2.project_root: [Root(20, 'provider', 100, 'a', 'omp')],
            },
        )
        for ordered in ((p1, p2), (p2, p1)):
            source = Processes()
            scope = ProjectScope({'project_1': ordered[0], 'project_2': ordered[1]}, {})
            report = memory.scan_memory_many(scope, source=source)

            assert sorted(source.sampled) == [10, 11, 12, 20, 21]
            assert report['coverage'] == 'partial'
            assert report['errors_by_reason'] == {'conflicting_owners': 1}
            assert report['process_count'] == 5 and report['rss_bytes'] == 740
            bad_key = 'project_1' if ordered[0] is p1 else 'project_2'
            ok_key = 'project_2' if ordered[0] is p1 else 'project_1'
            assert report['by_project'][bad_key]['errors_by_reason'] == {'conflicting_owners': 1}
            assert report['by_project'][ok_key]['errors_by_reason'] == {}
            assert report['by_project'][bad_key]['process_count'] == 3
            assert report['by_project'][bad_key]['by_agent'] == {}
            assert report['by_project'][bad_key]['by_provider'] == {}
            assert report['by_project'][bad_key]['by_role']['unattributed']['process_count'] == 3
            assert report['by_project'][ok_key]['process_count'] == 2
            assert report['by_project'][ok_key]['by_agent']['a']['rss_bytes'] == 410
            assert report['by_project'][ok_key]['by_provider']['omp']['rss_bytes'] == 410


def test_invalid_targets_untrusted_idle_duplicate_id_and_privacy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    p1 = _project(tmp_path, 'running', 'a' * 64)
    p2 = _project(tmp_path, 'idle', 'b' * 64)
    p3 = _project(tmp_path, 'untrusted', None, trusted=False, errors={'identity_missing': 1})
    _roots_by_project(monkeypatch, {p1.project_root: [Root(30, 'core', 100)], p2.project_root: []})

    mixed_scope = ProjectScope(
        {'project_1': p1, 'project_2': p2, 'project_3': p3},
        {'project_anchor_not_found': 1},
    )
    mixed = memory.scan_memory_many(mixed_scope, source=Processes())
    assert mixed['coverage'] == 'partial'
    assert mixed['errors_by_reason'] == {
        'project_anchor_not_found': 1,
        'identity_missing': 1,
        'project_untrusted': 1,
    }
    assert mixed['by_project']['project_1']['process_count'] == 1
    assert mixed['by_project']['project_1']['rss_bytes'] == 300
    assert mixed['by_project']['project_2']['process_count'] == 0
    assert mixed['by_project']['project_2']['rss_bytes'] == 0
    assert mixed['by_project']['project_2']['pss_bytes'] == 0
    assert mixed['by_project']['project_2']['footprint_bytes'] is None
    assert mixed['by_project']['project_3']['process_count'] is None
    assert mixed['by_project']['project_3']['rss_bytes'] is None
    assert mixed['by_project']['project_3']['pss_bytes'] is None
    assert mixed['by_project']['project_3']['errors_by_reason'] == {'identity_missing': 1, 'project_untrusted': 1}

    empty = memory.scan_memory_many(ProjectScope({}, {}), source=Processes())
    assert empty['coverage'] == 'partial' and empty['rss_bytes'] is None
    assert empty['errors_by_reason'] == {'scope_invalid': 1}

    empty_err = memory.scan_memory_many(
        ProjectScope({}, {'project_anchor_not_found': 1}),
        source=Processes(),
    )
    assert empty_err['coverage'] == 'partial'
    assert empty_err['process_count'] is None and empty_err['rss_bytes'] is None
    assert empty_err['by_project'] == {}

    hostile_scope = ProjectScope(
        {'/secret/path': p1, 'shared': p2, 'global': p1},
        {'/etc/shadow': 1},
    )
    hostile = memory.scan_memory_many(hostile_scope, source=Processes())
    assert hostile['coverage'] == 'partial'
    assert hostile['errors_by_reason'] == {'unknown_reason': 1, 'invalid_project_key': 3}
    assert hostile['by_project'] == {} and hostile['process_count'] is None
    hostile_json = json.dumps(hostile)
    assert '/secret/path' not in hostile_json and '/etc/shadow' not in hostile_json

    dup_id = 'c' * 64
    dup_scope = ProjectScope(
        {
            'project_1': _project(tmp_path, 'dup-1', dup_id),
            'project_2': _project(tmp_path, 'dup-2', dup_id),
        },
        {},
    )
    dup = memory.scan_memory_many(dup_scope, source=Processes())
    assert dup['coverage'] == 'partial'
    assert dup['errors_by_reason'] == {'identity_conflict': 2}
    assert dup['by_project'] == {} and dup['process_count'] is None
    assert dup_id not in json.dumps(dup)

    malformed = memory.scan_memory_many(None, source=Processes())  # type: ignore[arg-type]
    assert malformed['coverage'] == 'partial'
    assert malformed['errors_by_reason'] == {'scope_invalid': 1}
    assert malformed['process_count'] is None and malformed['by_project'] == {}


def test_unknown_metrics_pid_reuse_fixed_budget_and_platform_degradation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    p1 = _project(tmp_path, 'proj-a', 'a' * 64)
    p2 = _project(tmp_path, 'proj-b', 'b' * 64)
    scope = ProjectScope({'project_1': p1, 'project_2': p2}, {})

    # Missing swap in project_1 invalidates only project_1 and top-level swap, never project_2 or PSS.
    class MissingSwap(Processes):
        def memory(self, pid: int) -> Memory:
            data = super().memory(pid)
            return replace(data, swap_pss_bytes=None) if pid == 11 else data

    _roots_by_project(
        monkeypatch,
        {
            p1.project_root: [Root(10, 'provider', 100, 'worker', 'codex')],
            p2.project_root: [Root(20, 'provider', 100, 'worker', 'omp')],
        },
    )
    partial = memory.scan_memory_many(scope, source=MissingSwap())
    assert partial['coverage'] == 'partial'
    assert partial['errors_by_reason'] == {'swap_pss_unavailable': 1}
    assert partial['swap_pss_bytes'] is None and partial['pss_bytes'] == 222
    assert partial['by_project']['project_1']['swap_pss_bytes'] is None
    assert partial['by_project']['project_1']['pss_bytes'] == 99
    assert partial['by_project']['project_2']['swap_pss_bytes'] == 41
    assert partial['by_project']['project_2']['pss_bytes'] == 123

    # PID reuse in project_1 drops its subtree without affecting project_2.
    class Reused(Processes):
        def info(self, pid: int) -> ProcessInfo:
            info = super().info(pid)
            return replace(info, start=999) if pid == 10 and pid in self.sampled else info

    _roots_by_project(
        monkeypatch,
        {
            p1.project_root: [Root(10, 'provider', 100, 'worker', 'codex')],
            p2.project_root: [Root(30, 'core', 100)],
        },
    )
    reused_source = Reused()
    reused = memory.scan_memory_many(scope, source=reused_source)
    assert reused['coverage'] == 'partial'
    assert reused['errors_by_reason'] == {'process_changed': 1}
    assert reused['by_project']['project_1']['errors_by_reason'] == {'process_changed': 1}
    assert reused['by_project']['project_2']['coverage'] == 'complete'
    assert sorted(reused_source.sampled) == [10, 30]
    assert reused['by_project']['project_1']['process_count'] is None
    assert reused['by_project']['project_2']['process_count'] == 1
    assert reused['by_project']['project_2']['rss_bytes'] == 300

    # Fixed overall _MAX_PROCESSES budget is shared across projects, never multiplied by project count.
    monkeypatch.setattr(memory, '_MAX_PROCESSES', 2)
    _roots_by_project(
        monkeypatch,
        {
            p1.project_root: [Root(10, 'provider', 100, 'worker', 'codex'), Root(30, 'core', 100)],
            p2.project_root: [Root(20, 'provider', 100, 'worker', 'omp')],
        },
    )
    budget_source = Processes()
    limited = memory.scan_memory_many(scope, source=budget_source)
    assert len(budget_source.sampled) == 2
    assert limited['coverage'] == 'partial'
    assert limited['errors_by_reason'] == {'process_limit': 1}
    assert all(p['errors_by_reason'] == {'process_limit': 1} for p in limited['by_project'].values())
    assert limited['process_count'] == 2
    assert limited['by_project']['project_1']['process_count'] == 2
    assert limited['by_project']['project_2']['process_count'] is None

    # Platform degradation: native source unavailable on macOS / unsupported platform.
    def unavailable() -> None:
        raise OSError('private libproc probe failure')

    monkeypatch.setattr(memory.sys, 'platform', 'darwin')
    monkeypatch.setattr(memory, '_native_source', unavailable)
    darwin_down = memory.scan_memory_many(scope)
    assert darwin_down['platform'] == 'macos'
    assert darwin_down['coverage'] == 'unsupported'
    assert darwin_down['errors_by_reason'] == {
        'process_unavailable': 1,
        'platform_unsupported': 1,
    }
    assert darwin_down['process_count'] is None and darwin_down['footprint_bytes'] is None
    assert darwin_down['by_project'] == {}
    assert 'private' not in json.dumps(darwin_down)

    monkeypatch.setattr(memory.sys, 'platform', 'win32')
    monkeypatch.setattr(memory, '_native_source', lambda: None)
    win = memory.scan_memory_many(scope)
    assert win['platform'] == 'unsupported'
    assert win['coverage'] == 'unsupported'
    assert win['errors_by_reason'] == {'platform_unsupported': 1}
    assert win['process_count'] is None and win['by_project'] == {}


def test_resolve_projects_scope_integration_dedup_conflict_missing_and_privacy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    for env_name in (
        'CCB_RUNTIME_STATE_HOME',
        'XDG_STATE_HOME',
        'WSL_INTEROP',
        'WSL_DISTRO_NAME',
        'CCB_MOBILE_HOST_STATE_HOME',
    ):
        monkeypatch.delenv(env_name, raising=False)
    monkeypatch.setattr(path_helpers, 'is_wsl', lambda: False)
    monkeypatch.setattr(path_helpers, '_account_home_dir', lambda: tmp_path / '.account-home')

    proj_a = tmp_path / 'secret-proj-a'
    proj_b = tmp_path / 'secret-proj-b'
    proj_c1 = tmp_path / 'secret-dup-1'
    proj_c2 = tmp_path / 'secret-dup-2'
    _write_identity(proj_a, project_id='a' * 64, project_slug='secret-alpha')
    _write_identity(proj_b, project_id='b' * 64, project_slug='secret-beta')
    _write_identity(proj_c1, project_id='c' * 64, project_slug='secret-dup1')
    _write_identity(proj_c2, project_id='c' * 64, project_slug='secret-dup2')

    scope = resolve_projects(
        tmp_path,
        [proj_a, proj_a, proj_b, proj_c1, proj_c2, tmp_path / 'missing-secret'],
    )
    assert list(scope.projects) == ['project_1', 'project_3']
    assert scope.errors_by_reason == {'invalid_project_path': 1, 'identity_conflict': 2}

    resolved_a = proj_a.resolve()
    resolved_b = proj_b.resolve()
    _roots_by_project(
        monkeypatch,
        {
            resolved_a: [Root(10, 'provider', 100, 'worker', 'codex')],
            resolved_b: [Root(20, 'provider', 100, 'worker', 'omp')],
        },
    )
    source = Processes()
    report = memory.scan_memory_many(scope, source=source)

    assert report['schema_version'] == 2
    assert report['scope'] == 'projects'
    assert report['coverage'] == 'partial'
    assert report['errors_by_reason'] == {'invalid_project_path': 1, 'identity_conflict': 2}
    assert list(report['by_project']) == ['project_1', 'project_3']
    assert report['by_project']['project_1']['rss_bytes'] == 330
    assert report['by_project']['project_3']['rss_bytes'] == 410
    assert report['rss_bytes'] == 740
    assert sorted(source.sampled) == [10, 11, 12, 20, 21]

    dumped = json.dumps(report)
    for forbidden in (
        'secret-proj-a',
        'secret-proj-b',
        'secret-dup',
        'missing-secret',
        'secret-alpha',
        'secret-beta',
        'a' * 64,
        'b' * 64,
        'c' * 64,
    ):
        assert forbidden not in dumped
