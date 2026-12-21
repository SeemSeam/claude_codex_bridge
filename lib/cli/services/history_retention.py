"""Retention is a lower bound, never authorization to unlink a transcript."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

from .agent_history_guards import ALL_MANAGED_PROVIDERS, TranscriptRecord


@dataclass(frozen=True)
class HistoryPolicy:
    mode: str
    retention_days: int
    keep_last: int
    provider: str

    def __post_init__(self) -> None:
        if self.mode not in ('age', 'count', 'clear_all'):
            raise ValueError('invalid_history_mode')
        if not isinstance(self.provider, str) or (self.provider != 'all' and self.provider not in ALL_MANAGED_PROVIDERS):
            raise ValueError('invalid_history_provider')
        days = self.retention_days
        if type(days) is not int or not (1 <= days <= 3650 if self.mode == 'age' else days == 0):
            raise ValueError('invalid_retention_days')
        count = self.keep_last
        if type(count) is not int or not (count == 0 if self.mode == 'clear_all' else 1 <= count <= 1000):
            raise ValueError('invalid_keep_last')

    def cutoff(self, now: float) -> float | None:
        return now - self.retention_days * 86400 if self.mode == 'age' else None

    def includes(self, provider: str) -> bool:
        return self.provider in ('all', provider)


def latest_paths(
    records: Sequence[TranscriptRecord],
    count: int,
    *,
    activity: Mapping[Path, int] | None = None,
    session_ids: Mapping[Path, str] | None = None,
    inactive: set[Path] | None = None,
) -> set[Path]:
    """One project per invocation. Rank distinct sessions, keeping every tie at N."""
    if count < 1:
        return set()
    groups: dict[tuple[str, str], dict[str | Path, int]] = defaultdict(dict)
    for item in records:
        if inactive and item.path in inactive:
            continue
        key = session_ids[item.path] if session_ids is not None else item.path
        timestamp = activity[item.path] if activity is not None else item.version.mtime_ns
        group = groups[item.agent, item.provider]
        group[key] = max(timestamp, group.get(key, timestamp))
    boundaries = {
        pair: sorted(times.values(), reverse=True)[min(count, len(times)) - 1]
        for pair, times in groups.items()
    }
    result: set[Path] = set()
    for item in records:
        pair = item.agent, item.provider
        key = session_ids[item.path] if session_ids is not None else item.path
        if pair in groups and key in groups[pair] and groups[pair][key] >= boundaries[pair]:
            result.add(item.path)
    return result
