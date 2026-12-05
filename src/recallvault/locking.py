"""Process locks with shared, same-thread reentrancy across instances."""

from __future__ import annotations

import os
from pathlib import Path
import threading
import time
from typing import BinaryIO

if os.name == "nt":
    import msvcrt
else:
    import fcntl


class VaultLockTimeoutError(TimeoutError):
    pass


class _LockState:
    def __init__(self) -> None:
        self.pid = os.getpid()
        self.mutex = threading.RLock()
        self.depth = 0
        self.stream: BinaryIO | None = None


_registry: dict[str, _LockState] = {}
_registry_guard = threading.Lock()


def _after_fork() -> None:
    global _registry, _registry_guard
    _registry = {}
    _registry_guard = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


class VaultLock:
    def __init__(self, vault_path: str | Path, timeout: float = 10.0):
        if timeout < 0:
            raise ValueError("Lock timeout must be non-negative")
        root = Path(vault_path).resolve()
        self.path = (root / ".cache" / "write.lock").resolve()
        if not self.path.is_relative_to(root):
            raise ValueError("Lock path escapes the vault")
        self.timeout = timeout
        key = os.path.normcase(str(self.path))
        with _registry_guard:
            self._state = _registry.setdefault(key, _LockState())
        self._local = threading.local()

    def acquire(self) -> VaultLock:
        # A forked child must acquire its own OS lock, even for an inherited object.
        if self._state.pid != os.getpid():
            with _registry_guard:
                self._state = _registry.setdefault(os.path.normcase(str(self.path)), _LockState())
            self._local = threading.local()
        deadline = time.monotonic() + self.timeout
        state = self._state
        if not state.mutex.acquire(timeout=self.timeout):
            raise VaultLockTimeoutError("Timed out waiting for vault write lock")
        try:
            if state.depth == 0:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                stream = self.path.open("a+b")
                try:
                    if stream.seek(0, os.SEEK_END) == 0:
                        stream.write(b"\0")
                        stream.flush()
                    while True:
                        try:
                            stream.seek(0)
                            if os.name == "nt":
                                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                            else:
                                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except (OSError, BlockingIOError):
                            if time.monotonic() >= deadline:
                                raise VaultLockTimeoutError("Timed out waiting for vault write lock") from None
                            time.sleep(min(0.05, max(0, deadline - time.monotonic())))
                except BaseException:
                    stream.close()
                    raise
                state.stream = stream
            state.depth += 1
            self._local.depth = getattr(self._local, "depth", 0) + 1
            return self
        except BaseException:
            state.mutex.release()
            raise

    def release(self) -> None:
        if self._state.pid != os.getpid() or not getattr(self._local, "depth", 0):
            raise RuntimeError("Lock is not held by this instance in this thread")
        state = self._state
        self._local.depth -= 1
        state.depth -= 1
        try:
            if state.depth == 0 and state.stream is not None:
                stream = state.stream
                state.stream = None
                try:
                    stream.seek(0)
                    if os.name == "nt":
                        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
                finally:
                    stream.close()
        finally:
            state.mutex.release()

    def __enter__(self) -> VaultLock:
        return self.acquire()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
