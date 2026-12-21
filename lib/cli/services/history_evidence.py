"""Provider-specific proofs, shared project/agent/provider retention decisions."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import hashlib
from pathlib import Path

from . import history_claude, history_droid, history_gemini, history_pi, history_wire
from .agent_history_guards import ControlBindingInfo, TranscriptRecord, analyze_codex_lineage, lexical_path
from .history_activity import codex_activity_ns
from .history_native import EvidenceReader, NativeContext, json_rows
from .history_retention import latest_paths

_PARSERS = {
    'pi': history_pi.parse, 'omp': history_pi.parse, 'claude': history_claude.parse,
    'gemini': history_gemini.parse, 'droid': history_droid.parse, 'deepseek': history_droid.parse,
    'kimi': history_wire.parse, 'grok': history_wire.parse, 'agy': history_wire.parse,
}


@dataclass
class ProviderEvidence:
    ids: dict[Path, str] = field(default_factory=dict)
    hashes: dict[Path, str] = field(default_factory=dict)
    roots: dict[Path, Path] = field(default_factory=dict)
    protected: set[Path] = field(default_factory=set)
    activity: dict[Path, int] = field(default_factory=dict)
    messages: dict[Path, int] = field(default_factory=dict)
    inactive: set[Path] = field(default_factory=set)
    digest: str = ''
    pin_latest: bool = False
    bound: Path | None = None

    def retention(self, items: list[TranscriptRecord], count: int) -> tuple[set[Path], set[Path]]:
        # Do not let touched legacy files or housekeeping displace a real conversation.
        messages = [item for item in items if item.path in self.messages]

        def ranked(n: int) -> set[Path]:
            paths = latest_paths(items, n, activity=self.activity, session_ids=self.ids, inactive=self.inactive)
            paths.update(latest_paths(messages, n, activity=self.messages, session_ids=self.ids))
            return paths

        newest = ranked(1)
        if self.pin_latest:
            self.protected.update(newest)
            self.protected.update(latest_paths(items, 1, session_ids=self.ids))
        keep = latest_paths(items, count, session_ids=self.ids)
        if count:
            keep.update(newest if count == 1 else ranked(count))
        return newest, keep


def _observed_binding(data: dict[str, object], provider: str, agent: str, runtime: Path,
                      reader: EvidenceReader) -> dict[str, object]:
    log = data.get(f'{provider}_completion_event_log')
    if not log:
        return data
    launch = data.get('ccb_session_id')
    if not isinstance(launch, str) or not launch.strip() or data.get('runtime_dir') != str(runtime):
        raise ValueError('invalid launch')
    token = hashlib.sha256(launch.encode()).hexdigest()[:16]
    path = runtime / 'completion' / f'{provider}-pane-{token}.events.jsonl'
    if log != str(path):
        raise ValueError('foreign observation log')
    raw = reader.read(runtime, path, 8 * 1024 * 1024)
    observed = None
    for event in json_rows(raw or b''):
        if (event.get('schema_version') == 1 and event.get('actor') == agent
                and event.get('launch_session_id') == launch and event.get('runtime_instance_id')
                and event.get('type') in ('extension_ready', 'native_session')):
            observed = event
    if observed is None:
        raise ValueError('missing launch observation')
    return {**data, **{f'{provider}_{key}': observed.get(f'{provider}_{key}')
                      for key in ('session_id', 'session_path')}}


def _native(items: list[TranscriptRecord], binding: ControlBindingInfo, project: Path,
            runtime_root: Path) -> ProviderEvidence:
    provider, agent = items[0].provider, items[0].agent
    agent_dir = runtime_root / 'agents' / agent
    state = agent_dir / 'provider-state' / provider
    runtime = agent_dir / 'provider-runtime' / provider
    data = binding.payload or {}
    reader = EvidenceReader()
    if provider in ('pi', 'omp'):
        data = _observed_binding(data, provider, agent, runtime, reader)
    sid, path = data.get(f'{provider}_session_id'), data.get(f'{provider}_session_path')
    proof = ProviderEvidence()
    bound = None
    if provider in ('grok', 'deepseek', 'agy') and not path:
        proof.pin_latest = True
    else:
        if not isinstance(path, str) or not path or not isinstance(sid, str) or not sid.strip():
            raise ValueError('missing binding')
        bound = Path(path)
        if provider in ('pi', 'omp'):
            directory = Path(data.get(f'{provider}_session_dir') or state / 'sessions')
            if not directory.is_relative_to(state) or '..' in directory.parts:
                raise ValueError('foreign session root')
            if not bound.is_absolute():
                bound = directory / bound
            if data.get(f'{provider}_session_dir') and not bound.is_relative_to(directory):
                raise ValueError('foreign session')
        proof.protected.add(bound)
    proof.bound = bound
    parents: set[str] = set()
    parse = _PARSERS[provider]
    for item in items:
        root = runtime if provider == 'agy' and item.path.is_relative_to(runtime) else state
        ctx = NativeContext(item, project, root, data, reader)
        session = parse(ctx)
        if not session.session_id:
            raise ValueError('missing session identity')
        proof.ids[item.path] = session.session_id
        proof.roots[item.path] = root
        proof.hashes[item.path] = reader.signatures[item.path][1]
        if session.protected or session.parents:
            proof.protected.add(item.path)
        parents.update(session.parents)
        if session.message_ns is not None:
            proof.messages[item.path] = session.message_ns
        if session.activity_ns is None and session.protected:
            proof.inactive.add(item.path)
        proof.activity[item.path] = session.activity_ns if session.activity_ns is not None else item.version.mtime_ns
    if bound is not None and proof.ids.get(bound) != sid:
        raise ValueError('bound transcript does not match')
    counts = Counter(proof.ids.values())
    for path, identity in proof.ids.items():
        if counts[identity] > 1 or identity in parents or str(path) in parents:
            proof.protected.add(path)
    proof.digest = hashlib.sha256(repr(sorted(reader.signatures.items())).encode()).hexdigest()
    return proof


def verify_provider(items: list[TranscriptRecord], binding: ControlBindingInfo,
                    project: Path, runtime_root: Path) -> ProviderEvidence:
    if items[0].provider != 'codex':
        if len(items) > 2000:
            raise RuntimeError('incomplete_evidence: history file budget exceeded')
        try:
            return _native(items, binding, project, runtime_root)
        except (ValueError, OSError, TypeError, RecursionError, OverflowError) as exc:
            raise RuntimeError('native_session_unverifiable: unsafe native session evidence') from exc

    agent = items[0].agent
    lineage = analyze_codex_lineage(runtime_root, agent, binding)
    if not lineage.ok:
        raise RuntimeError(f'{lineage.block_reason or "codex_lineage_unverifiable"}: cannot verify lineage')
    root = runtime_root / 'agents' / agent / 'provider-state' / 'codex' / 'home' / 'sessions'
    proof = ProviderEvidence(ids=lineage.session_ids_by_path, hashes=lineage.meta_digests_by_path,
                             protected=set(lineage.protected_paths), digest=lineage.archive_digest,
                             roots={item.path: root for item in items}, bound=lexical_path(binding.session_path))
    proof.activity = codex_activity_ns(items, inactive=proof.inactive, verified_messages=proof.messages)
    if any(not proof.ids.get(item.path) or not proof.hashes.get(item.path) for item in items):
        raise RuntimeError('codex_lineage_unverifiable: missing verified session metadata')
    return proof
