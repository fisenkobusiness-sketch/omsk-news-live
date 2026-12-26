import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import member_cleanup as cleanup
import profile_evidence as evidence


class AmnestyRecheckTests(unittest.TestCase):
    def upsert(self, state, fingerprint, reason="profile_evidence", name="Имя"):
        return cleanup._upsert_candidate(
            state, platform="Telegram", group_key="one", group_name="Канал",
            user_id=123, display_name=name, profile_url="", reason="Проверить",
            reason_code=reason, review_fingerprint=fingerprint,
        )

    def test_only_new_evidence_reopens_and_keeps_history(self):
        state = {"candidates": {}}
        candidate, _ = self.upsert(state, ["old"])
        candidate["notified_at"] = 1
        cleanup._transition_candidate(state, candidate, "excluded")
        unchanged, new = self.upsert(state, ["old"], name="Новое имя")
        self.assertFalse(new)
        self.assertEqual(unchanged["status"], "excluded")
        self.assertFalse(self.upsert(state, ["new"], reason="profile_probe")[1])
        reopened, new = self.upsert(state, ["old", "new"])
        self.assertTrue(new)
        self.assertEqual(reopened["status"], "pending")
        self.assertNotIn("notified_at", reopened)
        self.assertIn("Ранее оставлен", reopened["reason"])
        self.assertEqual(reopened["amnesty_history"][0]["fingerprint"], ["old"])
        cleanup._transition_candidate(state, reopened, "excluded")
        self.assertEqual(len(reopened["amnesty_history"]), 2)
        self.assertFalse(self.upsert(state, ["old", "new"])[1])

    def test_legacy_and_blocked_decisions(self):
        state = {"candidates": {}}
        candidate, _ = self.upsert(state, None)
        candidate["status"] = "excluded"
        self.assertFalse(self.upsert(state, [])[1])
        self.assertTrue(self.upsert(state, ["new"])[1])
        candidate["status"] = "removed"
        self.assertFalse(self.upsert(state, ["another"])[1])
        self.assertEqual(candidate["status"], "removed")

    def test_fingerprints_ignore_names_and_track_meaningful_links(self):
        def result(bio):
            return Obj(full_user=Obj(about=bio), users=[Obj(first_name="Имя")])
        a = evidence.review_fingerprint(result("Перейди https://example.com/a"), photo_visible=True)
        b = evidence.review_fingerprint(result("Перейди https://example.com/b"), photo_visible=True)
        self.assertTrue(a)
        self.assertNotEqual(a, b)
        self.assertEqual(a, evidence.review_fingerprint(result("Перейди https://example.com/a"), photo_visible=True))
        self.assertEqual([], evidence.review_fingerprint(result("Обычное имя"), photo_visible=True))
        self.assertEqual([], evidence.review_fingerprint(result("Перейди https://example.com/a"), photo_visible=False))


if __name__ == "__main__":
    unittest.main()
