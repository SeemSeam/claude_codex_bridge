from __future__ import annotations

import threading
from time import monotonic
from typing import Any, Callable

_WORKER_JOIN_TIMEOUT_S = 2.0


class ResidencyExecutor:
    """Single-flight background executor keyed by agent.

    One worker thread runs one key at a time, which keeps a project at one
    attempt in flight. A hint for a key that is already queued is dropped; a hint
    for the running key queues exactly one rerun, so a burst of hints costs at
    most one running evaluation plus one rerun. The thread is a daemon, starts
    lazily and exits as soon as nothing is due, so an owner that is never closed
    leaks nothing.
    """

    def __init__(
        self,
        run: Callable[[str], None],
        *,
        name: str = 'ccbd-residency',
        monotonic: Callable[[], float] = monotonic,
    ) -> None:
        self._run = run
        self._name = name
        self._monotonic = monotonic
        self._condition = threading.Condition()
        self._due: dict[str, None] = {}
        self._delayed: dict[str, float] = {}
        self._in_flight: str | None = None
        self._thread: threading.Thread | None = None
        self._closed = False
        self._last_error: str | None = None

    def submit(self, key: str, *, delay_s: float = 0.0, expedite: bool = False) -> bool:
        """Queue a key. An explicit action may advance a delayed key to run now."""
        with self._condition:
            if self._closed or key in self._due:
                return False
            if key in self._delayed:
                if not expedite:
                    return False
                del self._delayed[key]
            self._start_locked()
            if delay_s > 0.0 and not expedite:
                self._delayed[key] = self._monotonic() + delay_s
            else:
                self._due[key] = None
            self._condition.notify_all()
            return key != self._in_flight

    def close(self) -> None:
        """Stop taking work and drop what is queued; an attempt in flight finishes fenced."""
        with self._condition:
            self._closed = True
            self._due.clear()
            self._delayed.clear()
            thread = self._thread
            self._condition.notify_all()
        if thread is not None and thread is not threading.current_thread():
            thread.join(_WORKER_JOIN_TIMEOUT_S)

    def stats(self) -> dict[str, Any]:
        with self._condition:
            return {
                'in_flight': self._in_flight,
                'queued': len(self._due),
                'delayed': len(self._delayed),
                'worker_alive': self._thread is not None and self._thread.is_alive(),
                'closed': self._closed,
                'last_error': self._last_error,
            }

    def _start_locked(self) -> None:
        if self._thread is not None:
            return
        try:
            thread = threading.Thread(target=self._loop, name=self._name, daemon=True)
            thread.start()
        except RuntimeError:
            # Interpreter shutdown: nothing can run any more.
            return
        self._thread = thread

    def _loop(self) -> None:
        while True:
            with self._condition:
                key = self._take_locked()
                # Idle: exit now; a later hint starts a fresh worker. Delayed
                # keys keep the worker until their backoff is due.
                while key is None and not self._closed and self._delayed:
                    self._condition.wait(self._wait_s_locked())
                    key = self._take_locked()
                if key is None:
                    self._thread = None
                    self._condition.notify_all()
                    return
                self._in_flight = key
            error = None
            try:
                self._run(key)
            except Exception as exc:
                # The attempt owns its failure handling; keep the worker alive
                # and leave an unexpected error visible instead of dropping it.
                error = f'{type(exc).__name__}: {exc}'
            finally:
                with self._condition:
                    self._in_flight = None
                    self._last_error = error or self._last_error
                    self._condition.notify_all()

    def _take_locked(self) -> str | None:
        if self._due:
            key = next(iter(self._due))
            del self._due[key]
            return key
        now = self._monotonic()
        for key, due in self._delayed.items():
            if due <= now:
                del self._delayed[key]
                return key
        return None

    def _wait_s_locked(self) -> float | None:
        if not self._delayed:
            return None
        return max(0.0, min(self._delayed.values()) - self._monotonic())


__all__ = ['ResidencyExecutor']
