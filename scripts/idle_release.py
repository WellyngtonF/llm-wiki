"""Release something large after a quiet period.

Nothing calls into a quiet process, so the release cannot wait for the next
request. One thread sleeps while the thing is held and ends with it. It is
registered with `inference_threads`, so a process that is exiting wakes it and
no release runs while the interpreter shuts down.
"""
from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Callable, Iterator

import inference_threads


class IdleRelease:
    """`release` runs once nobody has been `in_use` for `idle_seconds`."""

    def __init__(self, release: Callable[[], None], idle_seconds: float, name: str) -> None:
        self._release = release
        self._idle_seconds = idle_seconds
        self._name = name
        self._lock = threading.Lock()
        self._users = 0
        self._last_used = time.monotonic()
        self._watching = False

    @contextlib.contextmanager
    def in_use(self) -> Iterator[None]:
        with self._lock:
            self._users += 1
        try:
            yield
        finally:
            with self._lock:
                self._users -= 1
                self._last_used = time.monotonic()

    def watch(self) -> None:
        """Make sure a thread is watching. Call it whenever the thing is held."""
        with self._lock:
            if self._watching:
                return
            self._watching = True
            self._last_used = time.monotonic()
        try:
            inference_threads.start(self._watch, name=self._name)
        except BaseException:
            self._stop_watching()
            raise

    def release_now(self) -> None:
        """Release before the quiet period is over, unless somebody is using it."""
        with self._lock:
            if not self._users:
                self._release()

    def _stop_watching(self) -> None:
        with self._lock:
            self._watching = False

    def _watch(self) -> None:
        while not inference_threads.stopping.wait(self._seconds_left()):
            if self._released():
                return
        self._stop_watching()

    def _seconds_left(self) -> float:
        with self._lock:
            quiet = 0.0 if self._users else time.monotonic() - self._last_used
        return max(0.0, self._idle_seconds - quiet)

    def _released(self) -> bool:
        """Release under the lock, so nobody starts using it half-way."""
        with self._lock:
            if self._users or time.monotonic() - self._last_used < self._idle_seconds:
                return False
            self._watching = False
            self._release()
            return True
