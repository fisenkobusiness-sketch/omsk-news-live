import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import telegram_session_lock as locks


class TelegramSessionLockTests(unittest.TestCase):
    def test_waiting_can_be_stopped_and_marker_is_removed(self):
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(locks, "LOCK_PATH", Path(folder) / "session.lock"):
            stop = threading.Event()
            stop.set()
            with locks.telegram_user_session_lock():
                with self.assertRaises(InterruptedError):
                    with locks.telegram_user_session_lock(stop_event=stop):
                        self.fail("The shared lock must remain exclusive")
            self.assertFalse(locks.telegram_session_has_waiters())
            self.assertEqual(list(Path(folder).glob("*.wait-*")), [])

    def test_waiter_marker_is_detected(self):
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(locks, "LOCK_PATH", Path(folder) / "session.lock"):
            (Path(folder) / "session.lock.wait-test").touch()
            self.assertTrue(locks.telegram_session_has_waiters())


if __name__ == "__main__":
    unittest.main()
