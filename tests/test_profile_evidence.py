import json
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import profile_evidence as evidence


def full(about="", channel_id=None, chats=(), stories=None):
    return SimpleNamespace(
        full_user=SimpleNamespace(about=about, personal_channel_id=channel_id, stories=stories),
        chats=chats,
    )


class ProfileEvidenceTests(unittest.TestCase):
    def test_bio_and_link_require_a_call_or_explicit_marker(self):
        self.assertIn("Био", evidence.profile_signal(full("Переходи https://example.org")))
        self.assertIsNone(evidence.profile_signal(full("Эксперт. Делюсь кейсами. https://example.org")))
        self.assertIsNone(evidence.profile_signal(full("Смотрю кино и читаю книги")))

    def test_associated_channel_title_is_checked(self):
        result = full(channel_id=42, chats=[SimpleNamespace(id=42, title="РАЗДЕНЬ ЛЮБУЮ")])
        self.assertIn("Связанный канал", evidence.profile_signal(result))
        other = full(channel_id=42, chats=[SimpleNamespace(id=43, title="порно")])
        self.assertIsNone(evidence.profile_signal(other))
        self.assertIn("Связанный канал", evidence.profile_signal(full(channel_id=42), channel_title="РАЗДЕНЬ ЛЮБУЮ"))

    def test_story_hidden_link_and_caption(self):
        story = SimpleNamespace(caption="Переходи", entities=[SimpleNamespace(url="https://example.org")],
                                media_areas=[])
        self.assertIn("Активная сторис", evidence.profile_signal(full(), SimpleNamespace(stories=[story])))
        area = SimpleNamespace(url="https://example.org")
        story = SimpleNamespace(caption="Жми", entities=[], media_areas=[area])
        self.assertIn("Активная сторис", evidence.profile_signal(full(stories=SimpleNamespace(stories=[story]))))

    def test_enrichment_discards_ordinary_probes_and_caches_only_signals(self):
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
                return full("Переходи https://example.org" if user_id == 1 else "")
            stories = [SimpleNamespace(caption="Жми", media_areas=[SimpleNamespace(url="https://example.org")],
                                       entities=[])] if user_id == 2 else []
            return SimpleNamespace(stories=SimpleNamespace(stories=stories))

        client.side_effect = request
        candidates = [{"user_id": i, "access_hash": i, "reason_code": "profile_probe"} for i in (1, 2, 3)]
        with tempfile.TemporaryDirectory() as temp, patch.dict(sys.modules, {"telethon": module}), \
             patch.object(evidence.time, "sleep"):
            path = Path(temp) / "cache.json"
            result, stats = evidence.enrich_candidates(candidates, lambda: client, nullcontext, path)
            self.assertEqual([x["user_id"] for x in result], [1, 2])
            self.assertTrue(all(x["reason_code"] == "profile_evidence" for x in result))
            self.assertEqual(stats["checked"], 3)
            self.assertNotIn("https://example.org", path.read_text(encoding="utf-8"))
            count = client.call_count
            evidence.enrich_candidates(candidates, lambda: client, nullcontext, path)
            self.assertEqual(client.call_count, count)

    def test_story_link_alone_needs_another_signal(self):
        story = SimpleNamespace(caption="", entities=[], media_areas=[SimpleNamespace(url="https://example.org")])
        stories = SimpleNamespace(stories=[story])
        self.assertIsNone(evidence.profile_signal(full(), stories))
        self.assertIn("Активная сторис", evidence.profile_signal(full(), stories, weak_nickname=True))

    def test_missing_data_does_not_create_evidence(self):
        self.assertIsNone(evidence.profile_signal(full(), SimpleNamespace(stories=[])))


if __name__ == "__main__":
    unittest.main()
