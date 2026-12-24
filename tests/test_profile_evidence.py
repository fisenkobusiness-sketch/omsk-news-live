import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import profile_evidence as evidence
import member_cleanup as cleanup


def full(about="", channel_id=None, chats=(), stories=None):
    return SimpleNamespace(
        full_user=SimpleNamespace(about=about, personal_channel_id=channel_id, stories=stories),
        chats=chats,
    )


class ProfileEvidenceTests(unittest.TestCase):
    def test_requires_all_three_markers(self):
        result = full("Переходи https://example.org")
        self.assertIsNone(evidence.profile_signal(result))
        self.assertIsNone(evidence.profile_signal(result, weak_nickname=True))
        self.assertIsNone(evidence.profile_signal(result, photo_visible=True))
        self.assertIsNone(evidence.profile_signal(full(), weak_nickname=True, photo_visible=True))
        self.assertIn("био", evidence.profile_signal(result, weak_nickname=True, photo_visible=True))
        self.assertIsNone(evidence.profile_signal(full("Порно"), weak_nickname=True, photo_visible=True))

    def test_nickname_variations(self):
        for name in ("Даша ☁️", "Оля Зайка", "Анюта Конфетка", "Миленочка", "Катенька"):
            self.assertTrue(cleanup._target_nickname(name), name)
        for name in ("Иван Иванов", "Елена Морозова", "Новости Омска"):
            self.assertFalse(cleanup._target_nickname(name), name)

    def test_story_link_and_linked_channel(self):
        story = SimpleNamespace(caption="", entities=[], media_areas=[SimpleNamespace(url="https://example.org")])
        stories = SimpleNamespace(stories=[story])
        self.assertIn("сторис", evidence.profile_signal(full(), stories, weak_nickname=True, photo_visible=True))
        result = full(channel_id=42, chats=[SimpleNamespace(id=42, title="РАЗДЕНЬ ЛЮБУЮ")])
        self.assertIn("связанный канал", evidence.profile_signal(result, weak_nickname=True, photo_visible=True))
        ordinary = full(channel_id=42, chats=[SimpleNamespace(id=42, title="Мои заметки")])
        self.assertIsNone(evidence.profile_signal(ordinary, weak_nickname=True, photo_visible=True))

    def test_enrichment_and_cache(self):
        module = ModuleType("telethon")
        module.functions = SimpleNamespace(
            users=SimpleNamespace(GetFullUserRequest=lambda id: ("full", id.user_id)),
            stories=SimpleNamespace(GetPeerStoriesRequest=lambda peer: ("story", peer.user_id)),
        )
        module.types = SimpleNamespace(InputPeerUser=lambda **kw: SimpleNamespace(**kw))
        client = Mock()
        client.is_user_authorized.return_value = True
        client.is_connected.return_value = True

        def request(req):
            kind, user_id = req
            if kind == "full":
                return full("https://example.org" if user_id == 1 else "")
            stories = [SimpleNamespace(caption="", media_areas=[SimpleNamespace(url="https://example.org")],
                                       entities=[])] if user_id == 2 else []
            return SimpleNamespace(stories=SimpleNamespace(stories=stories))

        client.side_effect = request
        candidates = [{"user_id": i, "access_hash": i, "reason_code": "profile_probe",
                       "target_nickname": True, "photo_visible": True} for i in (1, 2, 3)]
        candidates.append({"user_id": 4, "reason_code": "profile_probe",
                           "target_nickname": False, "photo_visible": True})
        with tempfile.TemporaryDirectory() as temp, patch.dict(sys.modules, {"telethon": module}), \
             patch.object(evidence.time, "sleep"):
            path = Path(temp) / "cache.json"
            result, stats = evidence.enrich_candidates(candidates, lambda: client, nullcontext, path)
            self.assertEqual([x["user_id"] for x in result], [1, 2])
            self.assertEqual(stats["checked"], 3)
            self.assertNotIn("https://example.org", path.read_text(encoding="utf-8"))
            count = client.call_count
            evidence.enrich_candidates(candidates, lambda: client, nullcontext, path)
            self.assertEqual(client.call_count, count)


if __name__ == "__main__":
    unittest.main()
