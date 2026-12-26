from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

from discovery.timeutils import utc_now


class MonitorLockError(RuntimeError):
    """Raised when another local monitor process already owns the lock."""


class MonitorInstanceLock:
    """Single-process cross-platform lock released automatically on process exit.

    On Windows uses ``msvcrt.locking`` on a one-byte region; on POSIX uses
    ``fcntl.flock``. The lock file is intentionally left on disk because the
    operating system releases the lock when the owning process terminates.
    """

    def __init__(self, path: str | Path, *, clock=utc_now) -> None:
        self.path = Path(path).expanduser().resolve()
        self._clock = clock
        self._fd: int | None = None

    @property
    def acquired(self) -> bool:
        return self._fd is not None

    def acquire(self) -> "MonitorInstanceLock":
        if self._fd is not None:
            return self
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if os.name == "nt":
                import msvcrt

                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                os.lseek(fd, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    raise MonitorLockError(
                        "Another monitor instance is already running for this database "
                        f"(lock file: {self.path})"
                    ) from exc
            else:
                import fcntl

                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    raise MonitorLockError(
                        "Another monitor instance is already running for this database "
                        f"(lock file: {self.path})"
                    ) from exc
            os.lseek(fd, 0, os.SEEK_SET)
            os.ftruncate(fd, 0)
            os.write(
                fd,
                (
                    f"pid={os.getpid()}\n"
                    f"started_at={self._clock().isoformat()}\n"
                    f"path={self.path}\n"
                ).encode("utf-8"),
            )
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        self._fd = fd
        return self

    def release(self) -> None:
        fd = self._fd
        if fd is None:
            return
        self._fd = None
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                import fcntl

                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def __enter__(self) -> "MonitorInstanceLock":
        return self.acquire()

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.release()


def monitor_lock_path_for_database(database_path: str | Path) -> Path:
    raw = str(database_path).strip()
    if not raw or raw == ":memory:":
        return Path.cwd() / "data" / "monitor.lock"
    return Path(raw).expanduser().resolve().with_suffix(
        Path(raw).suffix + ".monitor.lock"
    )
