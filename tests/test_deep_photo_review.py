import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import deep_member_scan as deep


class UserProfilePhoto:
    pass


class DeepPhotoTests(unittest.TestCase):
    def test_ordinary_names_are_included_only_in_deep_photo_review(self):
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(deep, "DATA_DIR", Path(temp)), \
             patch.object(deep, "DB_FILE", Path(temp) / "scan.sqlite3"):
            users = [
                SimpleNamespace(id=1, first_name="Арина", last_name="Добровольская",
                                username="", access_hash=123, photo=UserProfilePhoto()),
                SimpleNamespace(id=2, first_name="Иван", last_name="Иванов",
                                username="", access_hash=456, photo=None),
                SimpleNamespace(id=3, first_name="Елена", last_name="",
                                username="", access_hash=789, min=True, photo=None),
            ]
            result = SimpleNamespace(users=users, participants=[SimpleNamespace(user_id=u.id) for u in users])
            with closing(deep._connect()) as db:
                deep._record_profiles(db, "group", result, lambda user: None)
                db.commit()
            self.assertEqual(deep.get_candidates("group", "Group"), [])
            candidates = deep.get_candidates("group", "Group", include_photo_probes=True)
            self.assertEqual([c["user_id"] for c in candidates], [1, 3])
            self.assertTrue(candidates[0]["photo_visible"])
            self.assertIsNone(candidates[1]["photo_visible"])
            self.assertEqual(candidates[0]["access_hash"], 123)


if __name__ == "__main__":
    unittest.main()
