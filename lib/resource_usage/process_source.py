from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class ProcessInfo:
    pid: int
    ppid: int
    start: int  # Native identity token, not rounded wall time.
    started_at: float  # Unix seconds, for comparison with runtime records only.
    name: str  # Local evidence only; never included in reports.


@dataclass(frozen=True)
class Memory:
    rss_bytes: int | None = None
    pss_bytes: int | None = None
    swap_pss_bytes: int | None = None
    footprint_bytes: int | None = None


class ProcessSource(Protocol):
    platform: str

    def info(self, pid: int) -> ProcessInfo: ...
    def children(self, pid: int) -> list[int]: ...
    def memory(self, pid: int) -> Memory: ...
