import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import profile_evidence as evidence
import member_cleanup as cleanup


def full(about="", channel_id=None, message_id=None, chats=(), stories=None):
    return SimpleNamespace(
        full_user=SimpleNamespace(about=about, personal_channel_id=channel_id,
                                  personal_channel_message=message_id, stories=stories),
        chats=chats, users=[],
    )


def fake_telethon():
    module = ModuleType("telethon")
    module.functions = SimpleNamespace(
        users=SimpleNamespace(GetFullUserRequest=lambda id: ("full", id.user_id)),
        stories=SimpleNamespace(GetPeerStoriesRequest=lambda peer: ("story", peer.user_id),
                                GetPinnedStoriesRequest=lambda peer, **kw: ("pinned", peer.user_id)),
        channels=SimpleNamespace(GetMessagesRequest=lambda channel, id: ("channel", id[0].id)),
    )
    module.types = SimpleNamespace(
        InputPeerUser=lambda **kw: SimpleNamespace(**kw),
        InputChannel=lambda **kw: SimpleNamespace(**kw),
        InputMessageID=lambda **kw: SimpleNamespace(**kw),
    )
    return module


def candidate(i, **kwargs):
    return {"user_id": i, "access_hash": i, "reason_code": "profile_probe",
            "photo_visible": True, "target_nickname": True, **kwargs}


class ProfileEvidenceTests(unittest.TestCase):
    def test_review_session_reuses_connection_across_batches(self):
        client = Mock()
        client.is_user_authorized.return_value = client.is_connected.return_value = True
        client.side_effect = lambda req: full("Порно смотри тут https://example.org")
        factory = Mock(return_value=client)
        lock = Mock(side_effect=nullcontext)
        with tempfile.TemporaryDirectory() as temp, patch.dict(sys.modules, {"telethon": fake_telethon()}), \
             patch.object(evidence.time, "sleep"):
            path = Path(temp) / "cache.sqlite3"
            with evidence.EvidenceSession(factory, lock) as session:
                for uid in (1, 2):
                    result, stats = evidence.enrich_candidates(
                        [candidate(uid)], factory, lock, path, review_all=True, session=session)
                    self.assertEqual(stats["checked"], 1)
                client.disconnect.assert_not_called()
            factory.assert_called_once()
            lock.assert_called_once()
            client.connect.assert_called_once()
            client.disconnect.assert_called_once()

    def test_review_session_releases_failed_connection(self):
        client = Mock()
        client.is_connected.return_value = True
        client.is_user_authorized.return_value = False
        with evidence.EvidenceSession(lambda: client, nullcontext) as session:
            with self.assertRaises(RuntimeError):
                session.get_client()
            client.disconnect.assert_called_once()

    def test_deep_review_all_names_uses_links_and_channels_without_photo_downloads(self):
        client = Mock()
        client.is_user_authorized.return_value = client.is_connected.return_value = True
        story = SimpleNamespace(caption="", media_areas=[SimpleNamespace(url="https://example.org/shop")])
        def request(req):
            if req == ("full", 1):
                return full(stories=SimpleNamespace(stories=[story]))
            if req == ("full", 2):
                return full(channel_id=42)
            self.fail(f"Unexpected request: {req}")
        client.side_effect = request
        items = [candidate(1, target_nickname=False), candidate(2, target_nickname=False),
                 candidate(3, target_nickname=False, photo_visible=False)]
        with tempfile.TemporaryDirectory() as temp, patch.dict(sys.modules, {"telethon": fake_telethon()}), \
             patch.object(evidence.time, "sleep"):
            result, stats = evidence.enrich_candidates(
                items, lambda: client, nullcontext, Path(temp) / "deep.db", review_all=True)
        self.assertEqual([r["reason_code"] for r in result], ["profile_evidence", "profile_evidence"])
        self.assertEqual(stats["checked"], 2)
        self.assertIn("вручную", result[0]["reason"])
        client.download_media.assert_not_called()

    def test_reset_forgets_only_selected_profile_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            deep, quick = Path(temp) / "deep.db", Path(temp) / "quick.db"
            entries = {str(i): {"at": int(evidence.time.time()), "status": "checked", "signal": None}
                       for i in (1, 2)}
            for path in (deep, quick):
                evidence._write_cache(path, entries)
            with patch.object(evidence, "CACHE_FILE", deep), patch.object(evidence, "QUICK_CACHE_FILE", quick):
                evidence.invalidate_evidence([1])
            for path in (deep, quick):
                self.assertEqual(set(evidence._read_cache(path, [1, 2])), {"2"})

    def test_characteristic_nickname_and_linked_story_are_reviewed(self):
        story = SimpleNamespace(caption="КЛИК ⬇️", media_areas=[SimpleNamespace(url="https://example.org/go")])
        stories = SimpleNamespace(stories=[story])
        self.assertTrue(cleanup._target_nickname("стася 🎠"))
        self.assertIsNotNone(evidence.linked_story_signal(stories, target_nickname=True))
        self.assertIsNone(evidence.linked_story_signal(stories, target_nickname=False))
        self.assertIsNone(evidence.linked_story_signal(
            SimpleNamespace(stories=[SimpleNamespace(caption="КЛИК")]), target_nickname=True))

    def test_pinned_publication_is_checked_after_active_stories(self):
        client = Mock()
        client.is_user_authorized.return_value = client.is_connected.return_value = True
        story = SimpleNamespace(caption="КЛИК ⬇️", media_areas=[SimpleNamespace(url="https://example.org/go")])
        def request(req):
            if req[0] == "full":
                return full(stories=SimpleNamespace(stories=[]))
            if req[0] == "pinned":
                return SimpleNamespace(stories=[story])
            self.fail("Unexpected request")
        client.side_effect = request
        with tempfile.TemporaryDirectory() as temp, patch.dict(sys.modules, {"telethon": fake_telethon()}), \
             patch.object(evidence.time, "sleep"):
            result, _ = evidence.enrich_candidates(
                [candidate(1)], lambda: client, nullcontext, Path(temp) / "deep.db")
        self.assertEqual(result[0]["reason_code"], "profile_evidence")
        self.assertIn("публикации", result[0]["reason"])

    def test_progress_reports_each_processed_profile(self):
        client = Mock()
        client.is_user_authorized.return_value = True
        client.is_connected.return_value = True
        client.side_effect = lambda req: full(stories=SimpleNamespace(stories=[]))
        updates = []
        with tempfile.TemporaryDirectory() as temp, patch.dict(sys.modules, {"telethon": fake_telethon()}), \
             patch.object(evidence.time, "sleep"):
            evidence.enrich_candidates(
                [candidate(1), candidate(2)], lambda: client, nullcontext,
                Path(temp) / "quick.db", quick=True, progress=updates.append)
        self.assertEqual(updates, [
            {"processed": 0, "total": 2}, {"processed": 1, "total": 2},
            {"processed": 2, "total": 2},
        ])

    def test_quick_checks_loaded_channel_even_without_matching_title(self):
        client = Mock()
        client.is_user_authorized.return_value = True
        client.is_connected.return_value = True
        channel = SimpleNamespace(id=42, access_hash=123, title="Личный канал")
        def request(req):
            if req[0] == "full":
                return full(channel_id=42, message_id=7, chats=[channel])
            if req[0] == "channel":
                return SimpleNamespace(messages=[SimpleNamespace(
                    id=7, message="Порно смотри тут https://example.org")])
            self.fail("Story lookup is unnecessary after a match")
        client.side_effect = request
        with tempfile.TemporaryDirectory() as temp, patch.dict(sys.modules, {"telethon": fake_telethon()}), \
             patch.object(evidence.time, "sleep"):
            result, _ = evidence.enrich_candidates(
                [candidate(1)], lambda: client, nullcontext, Path(temp) / "quick.db", quick=True)
            self.assertIn("канала", result[0]["reason"])

    def test_quick_story_requires_explicit_destination_and_action(self):
        def stories(caption, url):
            return SimpleNamespace(stories=[SimpleNamespace(
                caption=caption, media_areas=[SimpleNamespace(url=url)])])
        self.assertIn("сторис", evidence.quick_story_signal(
            stories("КЛИК ⬇️", "https://onlyfans.com/example")))
        self.assertIsNone(evidence.quick_story_signal(stories("КЛИК ⬇️", "https://example.org")))
        self.assertIsNone(evidence.quick_story_signal(stories("Мой профиль", "https://onlyfans.com/example")))

    def test_quick_returns_story_evidence_for_manual_review(self):
        client = Mock()
        client.is_user_authorized.return_value = True
        client.is_connected.return_value = True
        stories = SimpleNamespace(stories=[SimpleNamespace(
            caption="КЛИК ⬇️", media_areas=[SimpleNamespace(url="https://onlyfans.com/example")])])
        client.side_effect = lambda req: full(stories=stories)
        with tempfile.TemporaryDirectory() as temp, patch.dict(sys.modules, {"telethon": fake_telethon()}), \
             patch.object(evidence.time, "sleep"):
            result, _ = evidence.enrich_candidates(
                [candidate(1)], lambda: client, nullcontext, Path(temp) / "quick.db", quick=True)
            self.assertEqual(result[0]["reason_code"], "profile_evidence")
            self.assertIn("сторис", result[0]["reason"])

    def test_quick_uses_successfully_loaded_linked_post_without_bio_link(self):
        client = Mock()
        client.is_user_authorized.return_value = True
        client.is_connected.return_value = True
        channel = SimpleNamespace(id=42, access_hash=123, title="ГОЛАЯ. БЕЗ ОДЕЖДЫ 🔥")
        def request(req):
            if req[0] == "full":
                return full(about="Делюсь практическими кейсами", channel_id=42,
                            message_id=7, chats=[channel])
            if req[0] == "channel":
                return SimpleNamespace(messages=[SimpleNamespace(id=7, message="БЕСПЛАТНЫЕ ГЕНЕРАЦИИ НА СТАРТЕ")])
            self.fail("Stories should not be requested after a match")
        client.side_effect = request
        with tempfile.TemporaryDirectory() as temp, patch.dict(sys.modules, {"telethon": fake_telethon()}), \
             patch.object(evidence.time, "sleep"):
            result, stats = evidence.enrich_candidates(
                [candidate(1, target_nickname=False)], lambda: client, nullcontext,
                Path(temp) / "quick.db", quick=True)
            self.assertEqual(stats["checked"], 1)
            self.assertEqual(result[0]["reason_code"], "profile_evidence")
            self.assertIn("связанного канала", result[0]["reason"])

    def test_quick_checks_ordinary_names_and_linked_channel_text(self):
        client = Mock()
        client.is_user_authorized.return_value = True
        client.is_connected.return_value = True
        channel = SimpleNamespace(id=42, access_hash=123, title="СНИМИ ТРУСИКИ. СЕЙЧАС")
        def request(req):
            if req[0] == "full":
                return full(channel_id=42, message_id=7, chats=[channel])
            if req[0] == "channel":
                return SimpleNamespace(messages=[SimpleNamespace(id=7, message="ПРЕВРАТИ ФОТО СВОЕЙ ПОДРУГИ")])
            self.fail("Story lookup is unnecessary after a match")
        client.side_effect = request
        with tempfile.TemporaryDirectory() as temp, patch.dict(sys.modules, {"telethon": fake_telethon()}), \
             patch.object(evidence.time, "sleep"):
            item = candidate(1, target_nickname=False, display_name="София")
            result, stats = evidence.enrich_candidates(
                [item], lambda: client, nullcontext, Path(temp) / "quick.db", quick=True)
            self.assertEqual(stats["checked"], 1)
            self.assertEqual(result[0]["reason_code"], "profile_evidence")
            self.assertIn("связанного канала", result[0]["reason"])
            result, stats = evidence.enrich_candidates(
                [item], lambda: client, nullcontext, Path(temp) / "deep.db")
            self.assertEqual(result, [])
            self.assertEqual(stats["checked"], 0)

    def test_quick_requires_textual_evidence_and_limits_requests(self):
        result = full(channel_id=42, chats=[SimpleNamespace(id=42, title="Новости 18+")])
        self.assertIsNone(evidence.quick_channel_signal(result, SimpleNamespace(message="Преврати фото")))
        client = Mock()
        client.is_user_authorized.return_value = True
        client.is_connected.return_value = True
        client.side_effect = lambda req: full(stories=SimpleNamespace(stories=[]))
        with tempfile.TemporaryDirectory() as temp, patch.dict(sys.modules, {"telethon": fake_telethon()}), \
             patch.object(evidence.time, "sleep"):
            _, stats = evidence.enrich_candidates(
                [candidate(i, target_nickname=False) for i in range(1, 202)],
                lambda: client, nullcontext, Path(temp) / "quick.db", quick=True)
            self.assertEqual(stats["checked"], 200)
            self.assertEqual(stats["deferred"], 1)

    def test_requires_photo_adult_invitation_and_link(self):
        for about in ("https://example.org", "Порно", "Просто 18+", "Смотри новости тут https://example.org"):
            self.assertIsNone(evidence.profile_signal(full(about), photo_visible=True))
        about = "Запретное найдёшь тут 🔞👇 https://example.org"
        self.assertIsNone(evidence.profile_signal(full(about), photo_visible=False))
        self.assertIn("био", evidence.profile_signal(full(about), photo_visible=True))

    def test_channel_and_story_require_text_and_link(self):
        result = full(channel_id=42)
        self.assertIsNone(evidence.profile_signal(result, photo_visible=True))
        message = SimpleNamespace(message="Запретное найдёшь тут 🔞👇",
                                  entities=[SimpleNamespace(url="https://example.org")])
        self.assertIn("канала", evidence.profile_signal(result, photo_visible=True, channel_message=message))
        story = SimpleNamespace(caption="Запретное найдёшь тут 🔞👇",
                                media_areas=[SimpleNamespace(url="https://example.org")])
        self.assertIn("сторис", evidence.profile_signal(full(), SimpleNamespace(stories=[story]), photo_visible=True))

    def test_nickname_variations_remain_available(self):
        for name in ("Даша ☁️", "Оля Зайка", "Анюта Конфетка", "Миленочка", "Катенька"):
            self.assertTrue(cleanup._target_nickname(name), name)
        for name in ("Иван Иванов", "Елена Морозова", "Новости Омска"):
            self.assertFalse(cleanup._target_nickname(name), name)

    def test_matching_nicknames_channel_and_bio_skip_stories(self):
        client = Mock()
        client.is_user_authorized.return_value = True
        client.is_connected.return_value = True
        calls = []
        def request(req):
            calls.append(req)
            kind, i = req
            if kind == "full":
                if i == 1:
                    return full("Запретное найдёшь тут 🔞👇 https://example.org")
                return full(channel_id=42, message_id=7,
                            chats=[SimpleNamespace(id=42, access_hash=123)])
            if kind == "channel":
                return SimpleNamespace(messages=[SimpleNamespace(id=7, message="Порно смотри тут https://example.org")])
            self.fail("Story request should be skipped")
        client.side_effect = request
        with tempfile.TemporaryDirectory() as temp, patch.dict(sys.modules, {"telethon": fake_telethon()}), \
             patch.object(evidence.time, "sleep"):
            path = Path(temp) / "cache.sqlite3"
            result, stats = evidence.enrich_candidates(
                [candidate(1), candidate(2), candidate(3, photo_visible=False)],
                lambda: client, nullcontext, path)
            self.assertEqual([x["user_id"] for x in result], [1, 2])
            self.assertEqual(stats["checked"], 2)
            self.assertEqual(calls, [("full", 1), ("full", 2), ("channel", 7)])

    def test_ordinary_names_and_missing_photos_do_not_request_profiles(self):
        client = Mock()
        with tempfile.TemporaryDirectory() as temp, patch.dict(sys.modules, {"telethon": fake_telethon()}):
            result, stats = evidence.enrich_candidates(
                [candidate(1, target_nickname=False), candidate(2, photo_visible=False)],
                lambda: client, nullcontext, Path(temp) / "cache.sqlite3")
            self.assertEqual(result, [])
            self.assertEqual(stats["checked"], 0)
            client.assert_not_called()
            client.connect.assert_not_called()

    def test_matches_become_review_cards_and_cache_avoids_repeating(self):
        client = Mock()
        client.is_user_authorized.return_value = True
        client.is_connected.return_value = True
        client.side_effect = lambda req: full("Порно смотри тут https://example.org")
        with tempfile.TemporaryDirectory() as temp, patch.dict(sys.modules, {"telethon": fake_telethon()}), \
             patch.object(evidence.time, "sleep"):
            path = Path(temp) / "cache.sqlite3"
            args = ([candidate(1)], lambda: client, nullcontext, path)
            result, stats = evidence.enrich_candidates(*args)
            self.assertEqual([x["reason_code"] for x in result], ["profile_evidence"])
            self.assertEqual(stats["checked"], 1)
            evidence.enrich_candidates(*args)
            self.assertEqual(client.call_count, 1)

    def test_flood_wait_pauses_without_caching_unchecked_profiles(self):
        class FloodWaitError(Exception):
            seconds = 90
        client = Mock()
        client.is_user_authorized.return_value = True
        client.is_connected.return_value = True
        client.side_effect = FloodWaitError()
        with tempfile.TemporaryDirectory() as temp, patch.dict(sys.modules, {"telethon": fake_telethon()}), \
             patch.object(evidence.time, "sleep"):
            path = Path(temp) / "cache.sqlite3"
            _, stats = evidence.enrich_candidates(
                [candidate(1), candidate(2)], lambda: client, nullcontext, path)
            self.assertEqual(stats["retry_after"], 90)
            self.assertEqual(stats["deferred"], 2)
            self.assertEqual(client.call_count, 1)
            self.assertEqual(evidence._read_cache(path, [1, 2]), {})

    def test_linked_channel_presence_alone_is_not_evidence(self):
        result = full(channel_id=42, message_id=7)
        self.assertIsNone(evidence.profile_signal(result, weak_nickname=True, photo_visible=True))
        message = SimpleNamespace(message="Новости 18+ https://example.org")
        self.assertIsNone(evidence.profile_signal(result, photo_visible=True, channel_message=message))

    def test_twenty_per_session_and_stop_between_requests(self):
        client = Mock()
        client.is_user_authorized.return_value = True
        client.is_connected.return_value = True
        client.side_effect = lambda req: full(stories=SimpleNamespace(stories=[]))
        sessions = []
        @contextmanager
        def lock():
            sessions.append(1)
            yield
        with tempfile.TemporaryDirectory() as temp, patch.dict(sys.modules, {"telethon": fake_telethon()}), \
             patch.object(evidence.time, "sleep"):
            _, stats = evidence.enrich_candidates(
                [candidate(i) for i in range(1, 22)], lambda: client, lock,
                Path(temp) / "cache.sqlite3")
            self.assertEqual(stats["checked"], 21)
            self.assertEqual(len(sessions), 2)
            stop = threading.Event()
            def stop_after_full(req):
                stop.set()
                return full()
            client.side_effect = stop_after_full
            _, stats = evidence.enrich_candidates(
                [candidate(100), candidate(101)], lambda: client, lock,
                Path(temp) / "other.sqlite3", stop_event=stop)
            self.assertEqual(stats["deferred"], 2)
            # Each characteristic nickname also checks pinned publications.
            self.assertEqual(client.call_count, 43)


if __name__ == "__main__":
    unittest.main()
