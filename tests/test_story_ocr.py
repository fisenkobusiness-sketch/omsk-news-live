import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import profile_evidence as evidence
from story_ocr import photo_thumbnail, MAX_PHOTO_BYTES
from test_profile_evidence import candidate, fake_telethon, full


def story(url=None):
    size = SimpleNamespace(type="x", w=800, h=1200, size=1000)
    media = SimpleNamespace(photo=SimpleNamespace(sizes=[size]))
    return SimpleNamespace(caption="", media=media,
                           media_areas=[SimpleNamespace(url=url)] if url else [])


class StoryOCRTests(unittest.TestCase):
    def test_single_story_requires_link_and_evidence(self):
        self.assertIsNone(evidence.single_story_signal(story("https://example.org/x"), "Клик"))
        self.assertIsNone(evidence.single_story_signal(story(), "Клик 18+"))
        self.assertIsNotNone(evidence.single_story_signal(story("https://example.org/x"), "Клик 18+"))
        self.assertIsNotNone(evidence.single_story_signal(story("https://onlyfans.com/x"), "Клик"))
        self.assertEqual(photo_thumbnail(story()), "x")
        self.assertIsNone(photo_thumbnail(SimpleNamespace(media=None)))

    def test_quick_scan_sends_linked_story_without_downloading_photo(self):
        client = Mock()
        client.is_user_authorized.return_value = client.is_connected.return_value = True
        client.side_effect = lambda req: full(stories=SimpleNamespace(stories=[story("https://example.org/x")]))
        client.download_media.return_value = b"photo"
        ocr = Mock()
        ocr.available.return_value = True
        ocr.recognize.return_value = "Клик 18+"
        with tempfile.TemporaryDirectory() as temp, patch.dict(sys.modules, {"telethon": fake_telethon()}), \
             patch.object(evidence.time, "sleep"):
            result, stats = evidence._enrich_candidates([candidate(1)], lambda: client, nullcontext,
                Path(temp) / "quick.db", quick=True, ocr=ocr)
        self.assertEqual(result[0]["reason_code"], "profile_evidence")
        self.assertEqual(stats["ocr_read"], 0)
        self.assertEqual(stats["linked_stories"], 1)
        client.download_media.assert_not_called()
        ocr.available.assert_not_called()

    def test_unlinked_story_does_not_trigger_review_or_ocr(self):
        client = Mock()
        client.is_user_authorized.return_value = client.is_connected.return_value = True
        client.side_effect = lambda req: full(stories=SimpleNamespace(stories=[story()]))
        ocr = Mock()
        ocr.available.return_value = False
        with tempfile.TemporaryDirectory() as temp, patch.dict(sys.modules, {"telethon": fake_telethon()}), \
             patch.object(evidence.time, "sleep"):
            _, stats = evidence._enrich_candidates([candidate(1, target_nickname=False)], lambda: client,
                nullcontext, Path(temp) / "quick.db", quick=True, ocr=ocr)
        self.assertEqual(stats["ocr_unavailable"], 0)
        ocr.available.assert_not_called()
        client.download_media.assert_not_called()

    def test_linked_channel_is_only_a_manual_review_signal(self):
        result = SimpleNamespace(full_user=SimpleNamespace(personal_channel_id=123))
        self.assertIn("вручную", evidence.quick_linked_channel_review(result))
        self.assertIsNone(evidence.quick_linked_channel_review(
            SimpleNamespace(full_user=SimpleNamespace(personal_channel_id=None))))


if __name__ == "__main__":
    unittest.main()
