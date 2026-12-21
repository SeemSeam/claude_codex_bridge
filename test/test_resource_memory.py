from __future__ import annotations

from dataclasses import replace
import json

import pytest

from resource_usage.discovery import ResourceProject
from resource_usage import memory
from resource_usage.process_roots import Root
from resource_usage.process_source import Memory, ProcessInfo


class Processes:
    platform = 'linux'

    def __init__(self):
        self.processes = {
            10: (1, 'node'), 11: (10, 'codex'), 12: (11, 'private-tool'),
            20: (1, 'bun'), 21: (20, 'private-tool'),
            30: (1, 'python3'), 40: (1, 'python3'), 50: (1, 'codex'),
            60: (1, 'codex'),
        }
        self.sampled = []

    def info(self, pid):
        if pid not in self.processes:
            raise ProcessLookupError('sensitive path')
        ppid, name = self.processes[pid]
        return ProcessInfo(pid, ppid, pid, float(pid), name)

    def children(self, pid):
        return [p for p, (parent, _) in self.processes.items() if parent == pid]

    def memory(self, pid):
        self.sampled.append(pid)
        if self.platform == 'macos':
            return Memory(rss_bytes=pid * 10, footprint_bytes=pid * 4)
        return Memory(rss_bytes=pid * 10, pss_bytes=pid * 3, swap_pss_bytes=pid)


@pytest.fixture
def project(tmp_path):
    return ResourceProject(tmp_path, tmp_path / '.ccb', (), {}, True, 'explicit', 'a' * 64)


def _claims(monkeypatch, *records):
    monkeypatch.setattr(memory, 'collect_roots', lambda project, errors: list(records))


@pytest.mark.parametrize('system', ['linux', 'macos'])
def test_default_executables_and_codex_shim_but_not_unrelated_shell(monkeypatch, project, system):
    source = Processes()
    source.platform = system
    source.processes = {1_001: (1, 'deepcode'), 1_002: (1, 'qodercli'), 1_003: (1, 'agent'),
                        1_004: (1, 'node'), 1_005: (1, 'bash')}
    _claims(monkeypatch, Root(1001, 'provider', 2000, 'one', 'deepseek'),
            Root(1002, 'provider', 2000, 'two', 'qoder'), Root(1003, 'provider', 2000, 'three', 'cursor'),
            Root(1004, 'helper', 2000, 'four', 'codex'), Root(1005, 'provider', 2000, 'five', 'codex'))
    report = memory.scan_memory(project, source=source)
    assert sorted(source.sampled) == [1001, 1002, 1003, 1004]
    assert report['errors_by_reason'] == {'stale_runtime': 1}
    assert report['by_provider']['codex'] == report['by_role']['helper']


@pytest.mark.parametrize('system', ['linux', 'macos'])
def test_trees_nested_claim_and_shared_service_count_once(monkeypatch, project, system):
    source = Processes()
    source.platform = system
    shared = Root(40, 'shared', 100)
    _claims(monkeypatch, Root(10, 'provider', 100, 'one', 'codex'),
            Root(11, 'helper', 100, 'one', 'codex'), Root(20, 'provider', 100, 'two', 'omp'),
            Root(30, 'core', 100), shared, shared, Root(50, 'helper', 100, 'one', 'codex'))
    report = memory.scan_memory(project, source=source)
    assert report['coverage'] == 'complete'
    assert sorted(source.sampled) == [10, 11, 12, 20, 21, 30, 40, 50]
    assert report['process_count'] == 8
    assert {k: v['rss_bytes'] for k, v in report['by_role'].items()} == {
        'core': 300, 'provider': 300, 'shared': 400, 'helper': 610, 'tool': 330,
    }
    assert report['by_agent']['one']['rss_bytes'] == 830
    assert report['by_agent']['two'] == report['by_provider']['omp']
    assert report['rss_bytes'] == 1940
    assert report['pss_bytes'] == (582 if system == 'linux' else None)
    assert report['swap_pss_bytes'] == (194 if system == 'linux' else None)
    assert report['footprint_bytes'] == (776 if system == 'macos' else None)
    assert 'private-tool' not in json.dumps(report)


def test_pid_reuse_and_invalid_links_exclude_subtree(monkeypatch, project):
    class Reused(Processes):
        def info(self, pid):
            info = super().info(pid)
            return replace(info, start=999) if pid == 10 and pid in self.sampled else info

    _claims(monkeypatch, Root(10, 'provider', 100, 'one', 'codex'),
            Root(20, 'provider', 19, 'two', 'omp'), Root(90, 'core', 100))
    source = Reused()
    report = memory.scan_memory(project, source=source)
    assert report['coverage'] == 'partial'
    assert report['errors_by_reason'] == {'stale_runtime': 1, 'process_gone': 1, 'process_changed': 1}
    assert report['process_count'] is None and report['pss_bytes'] is None
    assert source.sampled == [10] and 'sensitive path' not in json.dumps(report)


def test_missing_swap_does_not_substitute_rss_or_invalidate_pss(monkeypatch, project):
    class Partial(Processes):
        def memory(self, pid):
            data = super().memory(pid)
            return replace(data, swap_pss_bytes=None) if pid == 11 else data

    _claims(monkeypatch, Root(10, 'provider', 100, 'one', 'codex'), Root(30, 'core', 100))
    report = memory.scan_memory(project, source=Partial())
    assert report['coverage'] == 'partial'
    assert report['errors_by_reason'] == {'swap_pss_unavailable': 1}
    assert report['swap_pss_bytes'] is None and report['pss_bytes'] == 189
    assert report['by_agent']['one']['swap_pss_bytes'] is None
    assert report['by_role']['core']['swap_pss_bytes'] == 30


def test_conflicting_agent_ownership_never_decided_by_iteration_order(monkeypatch, project):
    records = [Root(10, 'provider', 100, agent, 'codex') for agent in ('a', 'b')]
    for order in (records, reversed(records)):
        _claims(monkeypatch, *order)
        report = memory.scan_memory(project, source=Processes())
        assert report['by_agent'] == {} and report['by_provider'] == {}
        assert report['by_role']['unattributed']['process_count'] == 3
        assert report['coverage'] == 'partial'


def test_untrusted_unsupported_and_empty_are_distinct(monkeypatch, project):
    monkeypatch.setattr(memory, '_native_source', lambda: None)
    assert memory.scan_memory(project)['coverage'] == 'unsupported'
    source = Processes()
    unknown = memory.scan_memory(replace(project, trusted=False), source=source)
    assert unknown['process_count'] is None and unknown['rss_bytes'] is None
    _claims(monkeypatch)
    empty = memory.scan_memory(project, source=source)
    assert empty['process_count'] == empty['rss_bytes'] == 0
    assert empty['footprint_bytes'] is None


def test_permission_error_and_process_budget(monkeypatch, project):
    class Denied(Processes):
        def memory(self, pid):
            raise PermissionError('private')

    _claims(monkeypatch, Root(10, 'provider', 100, 'one', 'codex'))
    monkeypatch.setattr(memory, '_MAX_PROCESSES', 2)
    report = memory.scan_memory(project, source=Denied())
    assert report['process_count'] == 2 and report['rss_bytes'] is None
    assert report['errors_by_reason'] == {'permission_denied': 2, 'process_limit': 1}
    assert 'private' not in json.dumps(report)


@pytest.mark.parametrize('platform', ['linux', 'macos'])
def test_unrelated_child_reparented_before_sampling(monkeypatch, project, platform):
    class Moved(Processes):
        def children(self, pid):
            return [60] if pid == 10 else []

    source = Moved()
    source.platform = platform
    _claims(monkeypatch, Root(10, 'provider', 100, 'one', 'codex'))
    report = memory.scan_memory(project, source=source)
    assert source.sampled == [10]
    assert report['coverage'] == 'partial' and report['errors_by_reason'] == {'process_changed': 1}
    assert report['rss_bytes'] == 100


def test_unavailable_darwin_interface_is_not_an_empty_snapshot(monkeypatch, project):
    def unavailable():
        raise OSError('private probe failure')

    monkeypatch.setattr(memory.sys, 'platform', 'darwin')
    monkeypatch.setattr(memory, '_native_source', unavailable)
    report = memory.scan_memory(project)
    assert report['platform'] == 'macos' and report['coverage'] == 'unsupported'
    assert report['process_count'] is None and report['footprint_bytes'] is None
    assert 'private' not in json.dumps(report)
