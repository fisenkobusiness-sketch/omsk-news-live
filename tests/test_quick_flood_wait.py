import sys
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import member_cleanup as cleanup


class QuickFloodWaitTests(unittest.TestCase):
    def test_wait_card_and_stop_button(self):
        group = next(iter(cleanup.TELEGRAM_TARGETS))
        stats = {"quick_collection": {"status": "rate_limited", "found": 10,
                                     "total": 200, "retry_until": int(time.time()) + 1800}}
        text, markup = cleanup._deep_control_payload(group, stats, None, {}, "quick")
        self.assertIn("Telegram попросил подождать до", text)
        self.assertIn("автоматически", text)
        self.assertEqual(markup["inline_keyboard"][0][0]["callback_data"], f"mc:qp:{group}")

    def test_wait_does_not_start_early(self):
        group = next(iter(cleanup.TELEGRAM_TARGETS))
        state = {"status": "rate_limited", "retry_until": int(time.time()) + 60}
        with patch.object(cleanup, "_quick_collection", return_value=state), \
             patch.object(cleanup, "_SCAN_LOCK") as lock, \
             patch.object(cleanup, "_deep_status_message"), \
             patch.object(cleanup, "_save_quick_collection"), \
             patch.object(cleanup, "_schedule_quick_wait") as schedule:
            self.assertFalse(cleanup._start_quick_collection("token", "42", group))
            lock.acquire.assert_not_called()
            schedule.assert_called_once_with("token", "42", group)

    def test_timer_resumes_only_after_deadline(self):
        group = next(iter(cleanup.TELEGRAM_TARGETS))
        state = {"status": "rate_limited", "retry_until": int(time.time()) + 60}
        timers = []

        def make_timer(delay, callback):
            timer = Mock()
            timers.append((delay, callback, timer))
            return timer

        with patch.object(cleanup, "_quick_collection", return_value=state), \
             patch.object(cleanup.threading, "Timer", side_effect=make_timer), \
             patch.object(cleanup, "_start_quick_collection", return_value=True) as start:
            try:
                cleanup._schedule_quick_wait("token", "42", group)
                self.assertGreater(timers[0][0], 0)
                state["retry_until"] = int(time.time()) - 1
                timers[0][1]()
                start.assert_called_once_with("token", "42", group, automatic=True)
            finally:
                cleanup._cancel_quick_wait(group)

    def test_cancelled_timer_cannot_restart(self):
        group = next(iter(cleanup.TELEGRAM_TARGETS))
        state = {"status": "rate_limited", "retry_until": int(time.time()) - 1}
        timer = Mock()
        with patch.object(cleanup, "_quick_collection", return_value=state), \
             patch.object(cleanup.threading, "Timer", return_value=timer) as factory, \
             patch.object(cleanup, "_start_quick_collection") as start:
            cleanup._schedule_quick_wait("token", "42", group)
            callback = factory.call_args.args[1]
            cleanup._cancel_quick_wait(group)
            callback()
            timer.cancel.assert_called_once()
            start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
