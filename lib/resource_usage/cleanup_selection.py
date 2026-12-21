"""Explicit, category-scoped cache cleanup. No caller-supplied paths or saved plans."""
from __future__ import annotations

from collections import defaultdict
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
import re
import stat
import sys

from storage.path_helpers import pathname_runtime_state_supported

from . import cleanup_preview as preview
from .discovery import ResourceProject, resolve_project
from .process_roots import _is_safe_agent_dir_name, _open_dir_nofollow, _open_subdir_nofollow


SELECTABLE_CATEGORIES = frozenset({
    'claude_tool_cache', 'gemini_tool_cache', 'claude_version_cache', 'pane_crash_log',
})
# Unlike streaming inventory, execution needs an exact, bounded list of names.
_MAX_ENTRIES = 100_000
_ALL_AGENTS = object()  # legacy project-wide selection: every candidate of the categories


class SelectionError(RuntimeError):
    """Only static codes may cross the UI/CLI boundary."""


def _selection(categories: list[str]) -> list[str]:
    if (not isinstance(categories, list) or not 0 < len(categories) <= len(SELECTABLE_CATEGORIES)
            or any(not isinstance(c, str) or c not in SELECTABLE_CATEGORIES for c in categories)
            or len(set(categories)) != len(categories)):
        raise SelectionError('invalid_selection')
    return sorted(categories)


def _agent(agent: object) -> str | None:
    if agent is None or (isinstance(agent, str) and _is_safe_agent_dir_name(agent)):
        return agent
    raise SelectionError('invalid_selection')


def _owner(parts: tuple[str, ...]) -> str | None:
    # Only a candidate nested inside ``agents/<name>/`` belongs to that agent.
    return parts[1] if len(parts) > 2 and parts[0] == 'agents' else None


def _guard(project: ResourceProject) -> None:
    if not (preview._FD_SCAN and preview._blocks_supported()
            and {os.unlink, os.rmdir, os.mkdir, os.stat} <= os.supports_dir_fd):
        raise SelectionError('unsupported')
    try:
        current = resolve_project(project.project_root, project=project.project_root)
    except ValueError:
        raise SelectionError('blocked') from None
    # A missing relocation target is not proof that the old local state owns
    # the startup mutex. Refuse to fall back to it when ccbd would relocate.
    if current.runtime_root is None and (
        os.environ.get('CCB_RUNTIME_STATE_HOME', '').strip()
        or not pathname_runtime_state_supported(current.ccb_dir)
    ):
        raise SelectionError('blocked')
    if (not project.trusted or not current.trusted or project.errors_by_reason
            or current.project_root != project.project_root or current.project_id != project.project_id
            or current.roots != project.roots or current.runtime_root != project.runtime_root
            or preview.cleanup_blockers(project) != {}):
        raise SelectionError('blocked')


def _mount(fd: int) -> int | None:
    # st_dev alone does not distinguish a bind mount of another project.
    if sys.platform == 'linux':
        with open(f'/proc/self/fdinfo/{fd}', 'rb') as info:
            for line in info:
                if line.startswith(b'mnt_id:'):
                    return int(line.split()[1])
        raise SelectionError('unsupported')
    return None


@contextmanager
def _directory(parent: int, name: str):
    fd, _, failure = _open_subdir_nofollow(parent, os.fstat(parent).st_dev, name)
    if failure or fd is None:
        raise SelectionError('blocked')
    try:
        if _mount(fd) != _mount(parent):
            raise SelectionError('blocked')
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _parent(root: int, parts: tuple[str, ...]):
    if not parts or parts[0] != 'agents' or '..' in parts:
        raise SelectionError('blocked')
    with ExitStack() as stack:
        fd = root
        for name in parts[:-1]:
            fd = stack.enter_context(_directory(fd, name))
        yield fd


def _stat(parent: int, name: str) -> os.stat_result:
    return os.stat(name, dir_fd=parent, follow_symlinks=False)


@contextmanager
def _startup_lock(root: int):
    # Same mutex as ccbd. Never truncate, follow, or block opening a special file.
    import fcntl
    try:
        os.mkdir('ccbd', 0o700, dir_fd=root)
    except FileExistsError:
        pass
    with _directory(root, 'ccbd') as ccbd:
        name = 'startup.lock'
        try:
            existing = _stat(ccbd, name)
        except FileNotFoundError:
            existing = None
        if existing and (not stat.S_ISREG(existing.st_mode) or existing.st_nlink != 1):
            raise SelectionError('blocked')
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        lock = os.open(name, flags, 0o600, dir_fd=ccbd)
        try:
            st = os.fstat(lock)
            if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or _mount(lock) != _mount(ccbd)
                    or st.st_dev != os.fstat(ccbd).st_dev):
                raise SelectionError('blocked')
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SelectionError('busy') from None

            def check_lock():
                if (os.fstat(lock).st_nlink != 1 or not os.path.samestat(st, _stat(ccbd, name))
                        or not os.path.samestat(os.fstat(ccbd), _stat(root, 'ccbd'))):
                    raise SelectionError('stale')
            check_lock()
            yield check_lock
        finally:
            os.close(lock)


def _version(st: os.stat_result) -> tuple[int, ...]:
    return (st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_nlink)


@dataclass(slots=True)
class _Entry:
    name: str
    version: tuple[int, ...]
    children: list[_Entry] | None


class _Manifest:
    def __init__(self, project: ResourceProject, root: int, categories: list[str], *, retain: bool,
                 agent: object = _ALL_AGENTS, selected: list[preview.CleanupCandidate] | None = None):
        self.retain = retain
        self.digest = hashlib.sha256()
        self.remaining = _MAX_ENTRIES
        self.logical = 0
        self.allocated = 0
        self.links: dict[int, int] = {}
        self.trees: list[tuple[tuple[str, ...], _Entry]] = []
        st = os.fstat(root)
        self.dev = st.st_dev
        runtime = project.runtime_root or project.ccb_dir
        anchor = project.ccb_dir.lstat()
        directory = project.project_root.lstat()
        scope = (project.project_id, str(project.project_root), directory.st_dev, directory.st_ino,
                 anchor.st_dev, anchor.st_ino, str(runtime), st.st_dev, st.st_ino, categories)
        if agent is _ALL_AGENTS:
            self._bind(('selection-v1',) + scope)
        else:
            self._bind(('agent-cache-v1',) + scope + (agent,))
        if selected is None:
            plan = preview.plan_in_project_cleanup(runtime, root_stat=st)
            if plan.blocked or plan.errors:
                raise SelectionError('blocked')
            selected = [item for item in plan.candidates if item.category in categories
                        and (agent is _ALL_AGENTS or _owner(item.path.relative_to(runtime).parts) == agent)]
        if not selected:
            raise SelectionError('stale')
        if agent is None:
            raise SelectionError('blocked')
        self.count = len(selected)
        self.remaining -= self.count
        for item in sorted(selected, key=lambda c: c.path):
            parts = item.path.relative_to(runtime).parts
            self._bind((item.category, parts))
            with _parent(root, parts) as parent:
                parent_stat = os.fstat(parent)
                self._bind((parent_stat.st_dev, parent_stat.st_ino))
                entry = self._capture(parent, parts[-1], 0, expected=item.stat_result)
                if entry is not None:
                    self.trees.append((parts, entry))
        self._bind((self.logical, self.allocated))

    def _bind(self, value: tuple) -> None:
        self.digest.update(json.dumps(value, separators=(',', ':')).encode('ascii'))
        self.digest.update(b'\n')

    def _capture(self, parent: int, name: str, depth: int, *, expected: os.stat_result | None = None) -> _Entry | None:
        if depth > preview.MAX_DEPTH or self.remaining < 0:
            raise SelectionError('blocked')
        st = _stat(parent, name)
        if st.st_dev != self.dev:
            raise SelectionError('blocked')
        version = _version(st)
        if expected is not None and version != _version(expected):
            raise SelectionError('stale')
        self._bind((depth, name, version, st.st_blocks))
        if stat.S_ISDIR(st.st_mode):
            with _directory(parent, name) as fd:
                if _version(os.fstat(fd)) != version:
                    raise SelectionError('stale')
                names = []
                with os.scandir(fd) as entries:
                    for entry in entries:
                        if self.remaining <= 0:
                            raise SelectionError('blocked')
                        self.remaining -= 1
                        names.append(entry.name)
                names.sort()
                children = []
                for child in names:
                    captured = self._capture(fd, child, depth + 1)
                    if captured is not None:
                        children.append(captured)
                if _version(os.fstat(fd)) != version:
                    raise SelectionError('stale')
                return _Entry(name, version, children) if self.retain else None
        # Never remove a symlink (even a nested one), socket, FIFO or device.
        if not stat.S_ISREG(st.st_mode) or st.st_nlink < 1:
            raise SelectionError('blocked')
        allocated = preview._allocated(st)
        if allocated is None:
            raise SelectionError('unsupported')
        self.logical += st.st_size
        if st.st_nlink > 1:
            self.links[st.st_ino] = self.links.get(st.st_ino, 0) + 1
        if st.st_nlink == 1 or self.links[st.st_ino] == st.st_nlink:
            self.allocated += allocated
        return _Entry(name, version, None) if self.retain else None


@dataclass
class _Progress:
    removed_links: dict[int, int]
    changed: bool = False


def _remove(parent: int, entry: _Entry, progress: _Progress) -> None:
    st = _stat(parent, entry.name)
    current = _version(st)
    previous = progress.removed_links.get(st.st_ino, 0)
    if previous:
        # Our own earlier unlinks change ctime and link count, not mtime or size.
        if current[:5] != entry.version[:5] or st.st_nlink + previous != entry.version[-1]:
            raise SelectionError('stale')
    elif current != entry.version:
        raise SelectionError('stale')
    if entry.children is None:
        os.unlink(entry.name, dir_fd=parent)
        progress.changed = True
        if st.st_nlink > 1:
            progress.removed_links[st.st_ino] = previous + 1
        return
    with _directory(parent, entry.name) as fd:
        if _version(os.fstat(fd)) != entry.version:
            raise SelectionError('stale')
        for child in entry.children:
            _remove(fd, child, progress)
        if not os.path.samestat(st, _stat(parent, entry.name)):
            raise SelectionError('stale')
        os.rmdir(entry.name, dir_fd=parent)
        progress.changed = True


@contextmanager
def _scope(project: ResourceProject):
    try:
        _guard(project)
        root, _, failure = _open_dir_nofollow(project.runtime_root or project.ccb_dir)
        if failure or root is None:
            raise SelectionError('blocked')
        try:
            yield root
        finally:
            os.close(root)
    except (OSError, ValueError, OverflowError):
        raise SelectionError('error') from None


def review_selection(project: ResourceProject, categories: list[str]) -> dict[str, object]:
    """Return a project-bound digest and totals, without creating a file or lock."""
    selected = _selection(categories)
    with _scope(project) as root:
        manifest = _Manifest(project, root, selected, retain=False)
        return {
            'categories': selected, 'candidate_count': manifest.count,
            'logical_bytes': manifest.logical, 'estimated_reclaimable_bytes': manifest.allocated,
            'digest': manifest.digest.hexdigest(),
        }


def execute_selection(project: ResourceProject, categories: list[str], digest: str) -> dict[str, object]:
    """Rebuild the exact selection under startup.lock; never invoke broad cleanup."""
    selected = _selection(categories)
    return {'categories': selected, 'removed_count': _execute(project, selected, digest, _ALL_AGENTS)}


def _execute(project: ResourceProject, selected: list[str], digest: str, agent: object) -> int:
    if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
        raise SelectionError('invalid_selection')
    progress = _Progress({})
    try:
        with _scope(project) as root, _startup_lock(root) as check_lock:
            _guard(project)
            manifest = _Manifest(project, root, selected, retain=True, agent=agent)
            if not hmac.compare_digest(manifest.digest.hexdigest(), digest):
                raise SelectionError('stale')
            _guard(project)
            for parts, entry in manifest.trees:
                check_lock()
                if not os.path.samestat(os.fstat(root), (project.runtime_root or project.ccb_dir).lstat()):
                    raise SelectionError('stale')
                with _parent(root, parts) as parent:
                    _remove(parent, entry, progress)
    except (SelectionError, KeyboardInterrupt):
        if progress.changed:
            raise SelectionError('partial') from None
        raise
    return len(manifest.trees)


def review_agent_caches(project: ResourceProject, *, agents: set[str] | None = None) -> list[dict[str, object]]:
    """Split a single read-only inventory into independent agent/category digests.

    Reject unattributed candidates; they cannot be authorized by selecting an agent.
    """
    with _scope(project) as root:
        runtime = project.runtime_root or project.ccb_dir
        plan = preview.plan_in_project_cleanup(runtime, root_stat=os.fstat(root))
        if plan.blocked or plan.errors:
            raise SelectionError('blocked')
        groups = defaultdict(list)
        for item in plan.candidates:
            if item.category in SELECTABLE_CATEGORIES:
                agent = _agent(_owner(item.path.relative_to(runtime).parts))
                if agent is None:
                    raise SelectionError('blocked')
                if agents is not None and agent not in agents:
                    continue
                groups[agent, item.category].append(item)
        result = []
        for (agent, category), items in sorted(groups.items()):
            manifest = _Manifest(project, root, [category], retain=False, agent=agent, selected=items)
            result.append({
                'agent': agent, 'category': category, 'candidate_count': manifest.count,
                'logical_bytes': manifest.logical, 'estimated_reclaimable_bytes': manifest.allocated,
                'digest': manifest.digest.hexdigest(),
            })
        return result


def execute_agent_cache(project: ResourceProject, agent: str | None, category: str, digest: str) -> dict[str, object]:
    """Remove exactly one reviewed (agent, category) group; same lock and drift rules as execute_selection."""
    agent = _agent(agent)
    selected = _selection([category])
    return {'agent': agent, 'category': category, 'removed_count': _execute(project, selected, digest, agent)}
