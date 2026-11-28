# 文件说明：提供跨平台进程文件锁，协调 JSON 记忆状态的并发访问。
"""跨平台进程文件锁，供 JSON 状态的多 worker 访问使用。"""

from __future__ import annotations

import os
import time
from pathlib import Path


class ProcessFileLock:
    """使用标准库实现的排他锁，不引入平台专用第三方依赖。"""

    def __init__(self, path: str | Path, timeout: float = 10.0):
        self.path = Path(path)
        self.timeout = max(0.1, float(timeout))
        self._handle = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.timeout
        while True:
            # The open belongs inside the retry loop. On Windows two processes
            # racing to create the same lock file make one of them fail the open
            # outright — with errno EACCES but no Win32 code at all — and it
            # clears within milliseconds. Opening once outside the loop, as this
            # did, turned that transient refusal into a PermissionError at the
            # caller while the file lock existed precisely to absorb it.
            try:
                handle = self.path.open("a+b")
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
                continue
            # Lock the byte range directly, including an empty file. Writing an
            # initialization byte before locking races with another Windows owner:
            # that owner's byte-range lock can reject the write/flush itself.
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._handle = handle
                return
            except (OSError, BlockingIOError):
                # A fresh handle per attempt, so the failed one must be closed
                # here; reusing it would keep a stale byte position for the
                # next lock call.
                handle.close()
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"获取文件锁超时: {self.path}")
                time.sleep(0.02)

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()

    def __enter__(self) -> "ProcessFileLock":
        self.acquire()
        return self

    def __exit__(self, *_exc) -> None:
        self.release()


__all__ = ["ProcessFileLock"]
