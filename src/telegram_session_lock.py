"""Cross-process lock for the shared Telegram user-session SQLite file."""
from __future__ import annotations

import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

ROOT = Path(__file__).resolve().parents[1]
LOCK_PATH = ROOT / ".secrets" / "telegram_user_session.lock"


def telegram_session_has_waiters() -> bool:
    """Detect other processes waiting for the shared session."""
    now = time.time()
    for path in LOCK_PATH.parent.glob(LOCK_PATH.name + ".wait-*"):
        try:
            if now - path.stat().st_mtime < 3600:
                return True
        except FileNotFoundError:
            continue
    return False


@contextmanager
def telegram_user_session_lock(stop_event=None) -> Iterator[None]:
    """Serialize readers of telegram_user.session across the monitor and review bot."""
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    marker = LOCK_PATH.with_name(LOCK_PATH.name + ".wait-" + uuid.uuid4().hex)
    with LOCK_PATH.open("a+b") as handle:
        def wait_for_lock():
            try:
                marker.touch(exist_ok=True)
                if stop_event is not None:
                    if stop_event.wait(0.25):
                        raise InterruptedError("Ожидание Telegram-сессии остановлено.")
                else:
                    time.sleep(0.25)
            except BaseException:
                marker.unlink(missing_ok=True)
                raise

        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    wait_for_lock()
            marker.unlink(missing_ok=True)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    wait_for_lock()
            marker.unlink(missing_ok=True)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
