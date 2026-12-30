import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import profile_evidence as evidence
from profile_links import extract_links, link_facts, repeated_signals
from test_profile_evidence import candidate, fake_telethon, full


class MessageEntityUrl:
    def __init__(self, offset, length):
        self.offset, self.length = offset, length


def story(caption, url):
    return SimpleNamespace(caption=caption, media_areas=[SimpleNamespace(url=url)])


class ProfileLinksTests(unittest.TestCase):
    def test_extracts_hidden_and_utf16_links(self):
        obj = SimpleNamespace(caption="🙂 https://example.org/a", entities=[MessageEntityUrl(3, 21)],
            media_areas=[SimpleNamespace(url="https://example.org/b")],
            reply_markup=SimpleNamespace(rows=[SimpleNamespace(buttons=[SimpleNamespace(url="https://example.org/c")])]))
        self.assertIn("https://example.org/a", extract_links(obj))
        self.assertIn("https://example.org/b", extract_links(obj))
        self.assertIn("https://example.org/c", extract_links(obj))

    def test_repeated_destination_requires_three_accounts_and_action(self):
        a = link_facts([story("Открыть", "https://example.org/go?utm_source=a")])
        b = link_facts([story("Click", "https://example.org/go?utm_source=b")])
        c = link_facts([story("Открыть", "https://example.org/go")])
        entries = {str(i): {"status": "checked", "facts": f} for i, f in enumerate((a, b, c))}
        self.assertFalse(repeated_signals(dict(list(entries.items())[:2])))
        self.assertEqual(len(repeated_signals(entries)), 3)
        plain = link_facts([story("Моя фотография", "https://example.org/go")])
        self.assertFalse(repeated_signals({str(i): {"status": "checked", "facts": plain} for i in range(3)}))

    def test_repeated_long_template_with_different_destinations(self):
        entries = {str(i): {"status": "checked", "facts": link_facts([
            story("Новая публикация для всех желающих посмотреть", f"https://example.org/{i}")])}
            for i in range(3)}
        self.assertEqual(len(repeated_signals(entries)), 3)

    def test_quick_scan_reuses_facts_and_returns_manual_candidates(self):
        client = Mock()
        client.is_user_authorized.return_value = client.is_connected.return_value = True
        client.side_effect = lambda req: full(stories=SimpleNamespace(stories=[story("Клик", "https://example.org/go")]))
        with tempfile.TemporaryDirectory() as temp, patch.dict(sys.modules, {"telethon": fake_telethon()}), \
             patch.object(evidence.time, "sleep"):
            path = Path(temp) / "quick.db"
            candidates = [candidate(i, target_nickname=False) for i in range(1, 4)]
            result, _ = evidence.enrich_candidates(candidates, lambda: client, nullcontext, path, quick=True)
            self.assertEqual(len(result), 3)
            self.assertTrue(all("ссылка" in item["reason"] for item in result))
            client.reset_mock()
            again, _ = evidence.enrich_candidates(candidates, lambda: client, nullcontext, path, quick=True)
            self.assertEqual(len(again), 3)
            client.assert_not_called()
            with closing(sqlite3.connect(path)) as db:
                facts = db.execute("SELECT facts_json FROM evidence LIMIT 1").fetchone()[0]
            self.assertNotIn("example.org", facts)


if __name__ == "__main__":
    unittest.main()
