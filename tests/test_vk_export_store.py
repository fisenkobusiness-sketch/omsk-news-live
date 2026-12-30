import asyncio
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from vk_export_store import import_csv, metrics, post_id, read_csv
from vk_export_automation import (
    _calendar_set_date, _choose_option, _dashboard_page, _error_detail, _open_date_calendar, _set_export_checkbox, _set_export_date,
    _wait_dashboard_export_icon, _export_with_retries, DownloadFailed,
    _wait_for_download, _save_export_batch, _close_tab, save_download,
    collection_flows, ensure_csv, export_icon, export_period, replay, safe_step, setup_steps, vk_url,
)


class ExportStoreTests(unittest.TestCase):
    def test_tab_close_failure_does_not_block_next_step(self):
        page = MagicMock()
        page.is_closed.return_value = False

        async def close(**kwargs):
            raise RuntimeError("Edge")

        page._impl_obj = type("Page", (), {"close": staticmethod(close)})()
        page._sync.side_effect = asyncio.run
        _close_tab(page)
        page._sync.assert_called_once()

    def test_replay_reuses_matching_dashboard(self):
        page = MagicMock()
        page.url = "https://vk.com/groups/dashboard/@omskgolos"
        title = page.get_by_text.return_value
        title.count.return_value = 1
        title.first.is_visible.return_value = True
        flow = {"group_id": 133335843, "kind": "common",
                "steps": [{"text": "Статистика"}, {"action": "open_export"}, {"text": "Экспортировать"}]}
        with patch("vk_export_automation._visible", return_value=[object()]), \
             patch("vk_export_automation._submit_export") as submit:
            self.assertIs(replay(page, flow), page)
        page.goto.assert_not_called()
        submit.assert_called_once_with(page, flow)

    def test_dashboard_export_uses_label_after_toolbar_changes(self):
        page = MagicMock()
        page.url = "https://vk.com/groups/dashboard/@omskgolos"
        button = object()
        with patch("vk_export_automation._wait_dashboard_export_icon", return_value=button) as labelled:
            result = export_icon(page, {"selector": "#old", "signature": "old"}, 133335843)
        self.assertIs(result, button)
        labelled.assert_called_once_with(page, 133335843)
        page.locator.assert_not_called()

    def test_batch_keeps_one_file_and_preserves_distinct_sections(self):
        first = "Дата;Охват\n25.12.2026;100\n".encode()
        second = "Дата;Возраст\n25.12.2026;25\n".encode()

        def save(data, group_id, kind, *, directory, **kwargs):
            path = directory / f"{time.time_ns()}.csv"
            path.write_bytes(data)
            return path

        with tempfile.TemporaryDirectory() as tmp, \
             patch("vk_export_automation.RUNTIME", Path(tmp)), \
             patch("vk_export_automation.DB", Path(tmp) / "stats.sqlite3"), \
             patch("vk_export_automation.save_download", side_effect=save):
            flow = {"group_id": 123, "kind": "posts"}
            _save_export_batch([first, first], flow, time.monotonic() + 5)
            output = Path(tmp) / "123_posts.csv"
            self.assertEqual(output.read_bytes(), first)
            _save_export_batch([first, first, second], flow, time.monotonic() + 5)
            self.assertEqual(list(Path(tmp).glob("*.csv")), [output])
            rows = read_csv(output.read_bytes())
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["Охват"], "100")
            self.assertEqual(rows[1]["Возраст"], "25")
            with closing(sqlite3.connect(Path(tmp) / "stats.sqlite3")) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM vk_export_files").fetchone()[0], 2)

    def test_missing_or_empty_file_is_not_accepted(self):
        download = MagicMock()
        download.suggested_filename = "stats.csv"
        with tempfile.TemporaryDirectory() as tmp, patch("vk_export_automation.RUNTIME", Path(tmp)), \
             patch("vk_export_automation.import_csv") as imported:
            with self.assertRaises(DownloadFailed):
                save_download(download, 123, "posts")
            download.save_as.side_effect = lambda path: Path(path).touch()
            with self.assertRaises(DownloadFailed):
                save_download(download, 123, "posts")
            imported.assert_not_called()

    def test_download_deadline_cancels_stalled_save(self):
        download = MagicMock()
        download.suggested_filename = "stats.csv"
        download._sync.side_effect = asyncio.run

        async def stalled_save(**kwargs):
            await asyncio.sleep(10)

        download._impl_obj = type("Artifact", (), {"save_as": staticmethod(stalled_save)})()
        with tempfile.TemporaryDirectory() as tmp, patch("vk_export_automation.RUNTIME", Path(tmp)):
            with self.assertRaises(DownloadFailed):
                save_download(download, 123, "posts", deadline=time.monotonic() + 0.02)
            self.assertEqual(list(Path(tmp).glob("*.csv")), [])
        download.cancel.assert_called_once()

    def test_download_with_deadline_is_imported(self):
        download = MagicMock()
        download.suggested_filename = "stats.csv"
        download._sync.side_effect = asyncio.run

        async def save_as(path):
            Path(path).write_text("Дата;Охват\n25.12.2026;100\n", encoding="utf-8")

        download._impl_obj = type("Artifact", (), {"save_as": staticmethod(save_as)})()
        with tempfile.TemporaryDirectory() as tmp, patch("vk_export_automation.RUNTIME", Path(tmp)), \
             patch("vk_export_automation.import_csv", return_value=(True, 1)) as imported:
            save_download(download, 123, "posts", deadline=time.monotonic() + 5)
            self.assertEqual(len(list(Path(tmp).glob("*.csv"))), 1)
            imported.assert_called_once()
        download.cancel.assert_not_called()

    def test_missing_and_canceled_downloads_retry_until_saved(self):
        page = MagicMock()
        downloads = []
        flow = {"group_id": 133335843, "kind": "posts"}
        waits = iter([False, True, True])
        def wait(*args):
            if not next(waits):
                raise TimeoutError("no CSV")
            downloads.append("csv")
        with patch("vk_export_automation.replay", return_value=page) as replay_flow, \
             patch("vk_export_automation._reopen_export", return_value=page) as reopen, \
             patch("vk_export_automation._wait_for_download", side_effect=wait), \
             patch("vk_export_automation._settle_downloads"), \
             patch("vk_export_automation._save_export_batch", side_effect=[DownloadFailed("canceled"), None]) as save, \
             patch("vk_export_automation.time.sleep"):
            self.assertIs(_export_with_retries(page, flow, downloads), page)
        replay_flow.assert_called_once()
        self.assertEqual(reopen.call_count, 2)
        self.assertEqual(save.call_count, 2)

    def test_import_error_does_not_repeat_export(self):
        page = MagicMock()
        with patch("vk_export_automation.replay", return_value=page), \
             patch("vk_export_automation._wait_for_download"), \
             patch("vk_export_automation._settle_downloads"), \
             patch("vk_export_automation._save_export_batch", side_effect=ValueError("bad CSV")), \
             patch("vk_export_automation._reopen_export") as reopen:
            with self.assertRaisesRegex(ValueError, "bad CSV"):
                _export_with_retries(page, {"group_id": 1, "kind": "posts"}, ["csv"])
        reopen.assert_not_called()

    def test_dashboard_waits_for_export_button_after_title_loads(self):
        page = MagicMock()
        page.url = "https://vk.com/groups/dashboard/@example"
        button = object()
        with patch("vk_export_automation._visible", side_effect=[[True], [], [True], [button]]):
            self.assertIs(_wait_dashboard_export_icon(page, 76091195), button)
        page.wait_for_timeout.assert_called_once_with(250)

    def test_vk_csv_stray_carriage_return_in_description(self):
        data = ('Раздел;Дата;Описание;Охват;Лайки\n'
                'Посты;25.12.2026;Первая\\rвторая строка;120;3\n'
                'Посты;25.12.2026;"Текст; ""цитата""";80;1\n').replace("\\r", "\r").encode("utf-8-sig")
        rows = read_csv(data)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["Описание"], "Первая вторая строка")
        self.assertEqual(rows[0]["Охват"], "120")
        self.assertEqual(rows[1]["Описание"], 'Текст; "цитата"')

    def test_crlf_and_preamble_are_preserved(self):
        data = "Статистика VK\r\nДата;Охват\r\n25.12.2026;42\r\n".encode("utf-8")
        self.assertEqual(read_csv(data), [{"Дата": "25.12.2026", "Охват": "42"}])

    def test_dashboard_can_open_in_another_tab(self):
        page, dashboard = MagicMock(), MagicMock()
        page.url = "https://vk.com/club76091195"
        dashboard.url = "https://vk.com/groups/dashboard/@example"
        page.is_closed.return_value = dashboard.is_closed.return_value = False
        page.context.pages = [page, dashboard]
        dashboard.get_by_text.return_value.count.return_value = 1
        dashboard.get_by_text.return_value.nth.return_value.is_visible.return_value = True
        self.assertIs(_dashboard_page(page, 76091195), dashboard)

    def test_shared_dashboard_error_keeps_reason(self):
        page = MagicMock()
        page.url = "https://vk.com/club76091195"
        flow = {"group_id": 76091195, "kind": "common", "shared_navigation": True,
                "steps": [{"action": "open_export"}, {"text": "Экспортировать"}]}
        with patch("vk_export_automation._dashboard_page", side_effect=ValueError("Панель не открылась")):
            with self.assertRaisesRegex(ValueError, "Панель не открылась"):
                replay(page, flow)

    def test_collection_reuses_navigation_for_both_reports_and_groups(self):
        steps = [{"text": "Статистика"}, {"action": "open_export"}, {"text": "Экспортировать"}]
        saved = [{"group_id": 133335843, "kind": "posts", "days": 30, "steps": steps}]
        flows = {(f["group_id"], f["kind"]): f for f in collection_flows(saved)}
        self.assertEqual(len(flows), 4)
        self.assertFalse(flows[133335843, "common"]["shared_navigation"])
        self.assertTrue(flows[76091195, "posts"]["shared_navigation"])
        self.assertTrue(flows[76091195, "common"]["shared_navigation"])
        self.assertEqual(flows[76091195, "common"]["steps"], steps)
        self.assertEqual(len(saved), 1)

    def test_daily_criterion_and_content_metrics(self):
        self.assertEqual(metrics({"Критерий": "Охват неподписчиков", "Значение": "1 234"})
                         ["reach_non_subscribers"], 1234)
        self.assertEqual(metrics({"Критерий": "Отписки", "Значение": "-3"})["unsubscribed"], -3)
        self.assertEqual(metrics({"Охват": "100", "Лайки": "2", "Закладки": "4"})["bookmarks"], 4)
        self.assertIsNone(metrics({"Критерий": "Пол", "Значение": "123"})["likes"])

    def test_error_detail_keeps_reason_without_tokens(self):
        detail = _error_detail(RuntimeError("Download.save_as: canceled https://example.org/?token=abc token=secret\nCall log"))
        self.assertIn("Download.save_as: canceled", detail)
        self.assertNotIn("example.org", detail)
        self.assertNotIn("secret", detail)
        self.assertNotIn("Call log", detail)

    def test_download_wait_retries_transient_error(self):
        page, downloads = MagicMock(), []
        page.is_closed.return_value = False
        def wait(_):
            if not getattr(wait, "retried", False):
                wait.retried = True
                raise RuntimeError("temporary")
            downloads.append("file")
        page.wait_for_timeout.side_effect = wait
        with patch("vk_export_automation.time.sleep"):
            _wait_for_download(page, downloads)
        self.assertEqual(downloads, ["file"])

    def test_download_wait_reports_closed_page(self):
        page = MagicMock()
        page.is_closed.return_value = True
        page.wait_for_timeout.side_effect = RuntimeError("closed")
        with self.assertRaisesRegex(RuntimeError, "Страница Edge закрыта"):
            _wait_for_download(page, [])

    def test_csv_and_group_link(self):
        data = "ID публикации;Охват\n42;100\n".encode("cp1251")
        self.assertEqual(read_csv(data)[0]["Охват"], "100")
        self.assertEqual(post_id({"Ссылка": "https://vk.ru/wall-123_42"}, 123), 42)
        self.assertIsNone(post_id({"Ссылка": "https://vk.ru/wall-456_42"}, 123))

    def test_import_is_idempotent_and_preserves_raw(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, db = Path(tmp) / "posts.csv", Path(tmp) / "stats.db"
            path.write_text("ID публикации;Охват\n42;100\n", encoding="utf-8-sig")
            self.assertEqual(import_csv(path, db, 123, "posts"), (True, 1))
            self.assertEqual(import_csv(path, db, 123, "posts"), (False, 1))
            with closing(sqlite3.connect(db)) as conn:
                self.assertEqual(conn.execute("SELECT post_id FROM vk_export_rows").fetchall(), [(42,)])
                self.assertIn("Охват", conn.execute("SELECT raw_json FROM vk_export_rows").fetchone()[0])

    def test_rejects_non_csv_and_untrusted_urls(self):
        with self.assertRaises(ValueError):
            read_csv(b"<html>not a report</html>")
        self.assertTrue(vk_url("https://vk.ru/club123"))
        self.assertFalse(vk_url("https://vk.ru.example.org/"))
        self.assertFalse(vk_url("https://vk.com@evil.example/"))

    def test_export_period_and_export_button(self):
        self.assertEqual(export_period(30, date(2026, 12, 25)),
                         (date(2026, 11, 26), date(2026, 12, 25)))
        self.assertTrue(safe_step("Экспортировать"))
        with self.assertRaises(ValueError):
            export_period(0)

    def test_setup_stops_at_export_dialog_without_download(self):
        icon = {"action": "open_export", "selector": "#arrow", "signature": "svg", "path": "/stats"}
        self.assertEqual(setup_steps([{"text": "Статистика"}, icon, icon]),
                         [{"text": "Статистика"}, icon, {"text": "Экспортировать"}])
        with self.assertRaises(ValueError):
            setup_steps([{"text": "Статистика"}])

    def test_csv_switches_from_excel_in_portal_and_is_idempotent(self):
        state = {"format": "excel", "menu": False, "clicks": 0}

        class Locator:
            def __init__(self, visible, click=lambda: None):
                self.visible, self.action = visible, click
            def count(self):
                return int(self.visible())
            def nth(self, _):
                return self
            def is_visible(self):
                return self.visible()
            def click(self, **_):
                self.action()
            def locator(self, _):
                return Locator(lambda: False)
            def evaluate(self, _):
                return True
            @property
            def first(self):
                return self
            def wait_for(self, **_):
                self.assert_visible()
            def assert_visible(self):
                if not self.visible():
                    raise AssertionError("not visible")

        def open_menu():
            state["menu"] = True
            state["clicks"] += 1

        def choose_csv():
            state.update(format="csv", menu=False)
            state["clicks"] += 1

        form, page = MagicMock(), MagicMock()
        form.locator.return_value.count.return_value = 0
        def form_text(text, **_):
            if (text == "CSV (.csv)" or
                    (hasattr(text, "fullmatch") and text.fullmatch("CSV (.csv)"))):
                return Locator(lambda: state["format"] == "csv")
            return Locator(lambda: state["format"] == "excel", open_menu)
        form.get_by_text.side_effect = form_text
        form.get_by_label.return_value.count.return_value = 0
        page.get_by_role.return_value = Locator(lambda: state["menu"], choose_csv)
        page.get_by_text.return_value = Locator(lambda: False)
        ensure_csv(page, form)
        ensure_csv(page, form)
        self.assertEqual(state, {"format": "csv", "menu": False, "clicks": 2})

    def test_replay_checks_export_icon_before_setting_dates(self):
        page = MagicMock()
        page.url = "https://vk.com/stats"
        icon = page.locator.return_value
        icon.count.return_value = 1
        icon.evaluate.return_value = "signature"
        text = page.get_by_text.return_value
        text.count.return_value = 1
        text.nth.return_value.is_visible.return_value = True
        page.get_by_role.return_value = text
        flow = {"group_id": 123, "kind": "posts", "steps": [
            {"action": "open_export", "selector": "#export", "signature": "signature", "path": "/stats"},
            {"text": "Экспортировать"}]}
        with patch("vk_export_automation._dashboard_page", return_value=page), \
             patch("vk_export_automation.set_export_dates") as dates, \
             patch("vk_export_automation.configure_export_form") as form:
            replay(page, flow)
        icon.click.assert_called_once()
        dates.assert_called_once()
        form.assert_called_once_with(page, "posts")
        icon.evaluate.return_value = "changed"
        labelled = MagicMock()
        labelled.count.return_value = 0
        page.locator.side_effect = lambda selector: labelled if selector.startswith('[aria-label=') else icon
        with patch("vk_export_automation._dashboard_page", return_value=page):
            with self.assertRaises(ValueError):
                replay(page, flow)

    def test_custom_data_dropdown_uses_visible_option(self):
        page, form, current, option = MagicMock(), MagicMock(), MagicMock(), MagicMock()
        form.locator.return_value.count.return_value = 0
        form.get_by_text.return_value.first.wait_for.return_value = None
        with patch("vk_export_automation._visible", return_value=[]), \
             patch("vk_export_automation.visible_one", return_value=current), \
             patch("vk_export_automation._open_format_list") as open_list, \
             patch("vk_export_automation._dropdown_options", return_value=[option]), \
             patch("vk_export_automation._click_dropdown_option") as click:
            _choose_option(page, form, "Посты", "current", "Данные для экспорта")
        open_list.assert_called_once()
        click.assert_called_once_with([option])

    def test_calendar_trigger_clicks_only_when_found(self):
        page, field = MagicMock(), MagicMock()
        field.evaluate.return_value = False
        self.assertFalse(_open_date_calendar(page, field))
        page.locator.assert_not_called()
        field.evaluate.return_value = True
        self.assertTrue(_open_date_calendar(page, field))
        page.locator.return_value.click.assert_called_once_with(timeout=2500)

    def test_calendar_moves_to_month_and_selects_day(self):
        page, field = MagicMock(), MagicMock()
        state = {"year": 2026, "month": 12}
        action = {}
        def evaluate(_, args):
            action.update(args)
            return dict(state)
        def click(**_):
            if action["action"] == "prev":
                state.update(year=2026, month=11)
        page.evaluate.side_effect = evaluate
        page.locator.return_value.click.side_effect = click
        _calendar_set_date(page, field, date(2026, 11, 26), "Дата начала")
        self.assertEqual(action, {"action": "day", "day": 26})
        self.assertEqual(page.locator.return_value.click.call_count, 2)

    def test_checkbox_changes_only_when_needed(self):
        page, form, caption = MagicMock(), MagicMock(), MagicMock()
        caption.evaluate.side_effect = [True, False]
        with patch("vk_export_automation.visible_one", return_value=caption):
            _set_export_checkbox(page, form, "Общее", False)
        caption.click.assert_called_once()

    def test_calendar_error_keeps_specific_reason(self):
        field = MagicMock()
        field.get_attribute.return_value = "text"
        field.input_value.return_value = "19.12.2026"
        field.is_editable.return_value = False
        with patch("vk_export_automation._date_field", return_value=field), \
             patch("vk_export_automation._calendar_set_date", side_effect=ValueError("Месяц не сменился")):
            with self.assertRaisesRegex(ValueError, "Месяц не сменился"):
                _set_export_date(MagicMock(), "Дата начала", date(2026, 11, 26))

    def test_date_can_be_set_by_native_input(self):
        field = MagicMock()
        field.get_attribute.return_value = "text"
        field.is_editable.return_value = True
        field.fill.side_effect = TimeoutError()
        field.press.side_effect = TimeoutError()
        field.input_value.side_effect = ["19.12.2026", "26.11.2026"]
        with patch("vk_export_automation._date_field", return_value=field), \
             patch("vk_export_automation._calendar_set_date") as calendar:
            _set_export_date(MagicMock(), "Дата начала", date(2026, 11, 26))
        field.evaluate.assert_called_once()
        calendar.assert_not_called()

    def test_date_types_digits_before_other_methods(self):
        page, field = MagicMock(), MagicMock()
        field.get_attribute.return_value = "text"
        field.is_editable.return_value = True
        field.input_value.side_effect = ["19.12.2026", "26.11.2026"]
        with patch("vk_export_automation._date_field", return_value=field), \
             patch("vk_export_automation._calendar_set_date") as calendar:
            _set_export_date(page, "Дата начала", date(2026, 11, 26))
        field.press_sequentially.assert_called_once_with("26112026", delay=100, timeout=6000)
        field.fill.assert_not_called()
        calendar.assert_not_called()


if __name__ == "__main__":
    unittest.main()
