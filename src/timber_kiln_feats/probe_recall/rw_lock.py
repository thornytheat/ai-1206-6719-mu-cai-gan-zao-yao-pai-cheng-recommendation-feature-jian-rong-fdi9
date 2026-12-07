"""Writer-preferred read/write lock built only from the Python standard library.

Recall (withdrawal) requests are *writers*: once a recall is waiting or
running, newly entering feature-assembly *readers* block until the recall has
taken effect.  This gives the required linearization guarantee:

    once a withdrawal is effective, no subsequently published feature frame
    may contain the withdrawn reading.

Multiple concurrent assemblies still proceed in parallel while no writer is
pending, which keeps the scheduling pipeline available.
"""

from __future__ import annotations

import threading
from typing import Any


class ReadWriteLock:
    """Reentrant-friendly writer-preferred RW lock using condition variables."""

    def __init__(self) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._readers = 0
        self._writer_active = False
        self._writers_waiting = 0
        # Reentrancy tracking for the thread that currently holds the write side.
        self._writer_thread: int | None = None
        self._writer_reentries = 0
        self._reader_owner_counts: dict[int, int] = {}

    # -- write side -------------------------------------------------------
    def acquire_write(self) -> None:
        tid = threading.get_ident()
        with self._cond:
            if self._writer_active and self._writer_thread == tid:
                self._writer_reentries += 1
                return
            self._writers_waiting += 1
            while self._writer_active or self._readers > 0:
                self._cond.wait()
            self._writers_waiting -= 1
            self._writer_active = True
            self._writer_thread = tid
            self._writer_reentries = 1

    def release_write(self) -> None:
        tid = threading.get_ident()
        with self._cond:
            if not self._writer_active or self._writer_thread != tid:
                raise RuntimeError("release_write called without holding the write lock")
            self._writer_reentries -= 1
            if self._writer_reentries == 0:
                self._writer_active = False
                self._writer_thread = None
                self._cond.notify_all()

    # -- read side --------------------------------------------------------
    def acquire_read(self) -> None:
        tid = threading.get_ident()
        with self._cond:
            # A thread already owning the write lock may also read (reentrant).
            if self._writer_active and self._writer_thread == tid:
                self._writer_reentries += 1
                return
            # Reentrant reads by the same reader thread.
            if tid in self._reader_owner_counts:
                self._reader_owner_counts[tid] += 1
                self._readers += 1
                return
            while self._writer_active or self._writers_waiting > 0:
                self._cond.wait()
            self._readers += 1
            self._reader_owner_counts[tid] = 1

    def release_read(self) -> None:
        tid = threading.get_ident()
        with self._cond:
            if self._writer_active and self._writer_thread == tid:
                # Read acquired reentrantly on top of an owned write lock.
                self._writer_reentries -= 1
                return
            if tid not in self._reader_owner_counts:
                raise RuntimeError("release_read called without holding the read lock")
            self._reader_owner_counts[tid] -= 1
            if self._reader_owner_counts[tid] == 0:
                del self._reader_owner_counts[tid]
            self._readers -= 1
            if self._readers == 0:
                self._cond.notify_all()

    # -- context managers -------------------------------------------------
    def read_locked(self) -> "_ReadLockGuard":
        return _ReadLockGuard(self)

    def write_locked(self) -> "_WriteLockGuard":
        return _WriteLockGuard(self)


class _ReadLockGuard:
    def __init__(self, rw: ReadWriteLock) -> None:
        self._rw = rw

    def __enter__(self) -> ReadWriteLock:
        self._rw.acquire_read()
        return self._rw

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._rw.release_read()


class _WriteLockGuard:
    def __init__(self, rw: ReadWriteLock) -> None:
        self._rw = rw

    def __enter__(self) -> ReadWriteLock:
        self._rw.acquire_write()
        return self._rw

    def __exit__(self, exc_type: Any, exc: Any, exc_tb: Any) -> None:
        self._rw.release_write()
