"""One ytdl-sub run at a time, across the app window and the scheduled task.

ytdl-sub can't lock its working folder on Windows ("Working directory lock not supported
in Windows"). Two runs then download the same video into the same temp folder, rename and
delete each other's files, and the video ends up without its thumbnail or chapters.

The lock is an OS file lock (msvcrt on Windows, flock on Linux) on <app data>/run.lock,
so it is released automatically if the process holding it exits or crashes.
"""
from __future__ import annotations

import datetime as dt
import os
import sys
from pathlib import Path

from .models import app_dir


class RunLock:
    def __init__(self, path: Path | None = None):
        self.path = path or (app_dir() / "run.lock")
        self.info_path = self.path.with_name(self.path.name + ".owner")
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self, owner: str) -> bool:
        """Take the lock without waiting. owner describes this run ("the app window",
        "the scheduled run") for whoever finds the lock taken."""
        if self._fd is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            if sys.platform == "win32":
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self._fd = fd
        try:
            self.info_path.write_text(f"{owner}\n{dt.datetime.now():%Y-%m-%d %H:%M}\n{os.getpid()}\n",
                                      encoding="utf-8")
        except OSError:
            pass
        return True

    def release(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            if sys.platform == "win32":
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            os.close(fd)

    def holder(self) -> str:
        """Who has the lock, e.g. "the scheduled run (started 2026-12-02 23:43)"."""
        try:
            owner, started, *_ = self.info_path.read_text(encoding="utf-8").splitlines()
            return f"{owner} (started {started})"
        except (OSError, ValueError):
            return "another Red Rip run"

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.release()
