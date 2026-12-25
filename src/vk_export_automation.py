"""Optional, local VK export recorder and replay worker. No passwords are collected."""
from __future__ import annotations

import argparse
import json
import re
import time
from pathlib import Path
from urllib.parse import urlparse

from vk_export_store import import_csv

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime" / "vk_exports"
FLOWS = RUNTIME / "flows.json"
PROFILE = ROOT / ".secrets" / "vk_export_browser"
DB = ROOT / "runtime" / "smm_poiskovik_engagement.sqlite3"
FORBIDDEN = re.compile(r"удал|опубликов|отправ|заблок|выйти|вступ|покин|сохранить пароль|войти|разрешить|delete|publish|send|log out|sign in", re.I)
ALLOWED_STEP = re.compile(
    r"^(?:управление|статистика|публикации|посты|контент|общее|аудитория|"
    r"экспорт|выгрузить|выгрузка|скачать|csv|период|за (?:день|неделю|месяц|\d+ дней)|"
    r"последние \d+ дней|сегодня|вчера)(?:$|\s|[.…])", re.I
)


def safe_step(text: str) -> bool:
    return bool(text and len(text) <= 100 and not FORBIDDEN.search(text) and ALLOWED_STEP.search(text))

RECORDER = r"""() => {
  if (window.__vkExportRecording) return;
  window.__vkExportRecording = true;
  document.addEventListener('click', e => {
    if (!e.isTrusted || !['vk.com','vk.ru','www.vk.com','www.vk.ru'].includes(location.hostname)) return;
    const target = e.target instanceof Element ? e.target : e.target.parentElement;
    if (!target || target.closest('input,textarea,select,[contenteditable=true]')) return;
    const el = target.closest('button,a,[role=button],[role=menuitem]') || target;
    const text = (el.innerText || el.getAttribute('aria-label') || '').trim().replace(/\s+/g,' ');
    if (!text || text.length > 100) return;
    window.__vkExportStep({text, tag: el.tagName.toLowerCase()}).catch(() => {});
  }, true);
}"""


def vk_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme == "https" and parsed.hostname in {"vk.com", "vk.ru", "www.vk.com", "www.vk.ru"}


def load_flows() -> list[dict]:
    if not FLOWS.exists():
        return []
    data = json.loads(FLOWS.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("Некорректный файл сценариев")
    return data


def save_flow(flow: dict) -> None:
    flows = [f for f in load_flows() if (f["group_id"], f["kind"]) != (flow["group_id"], flow["kind"])]
    flows.append(flow)
    RUNTIME.mkdir(parents=True, exist_ok=True)
    temp = FLOWS.with_suffix(".tmp")
    temp.write_text(json.dumps(flows, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(FLOWS)


def save_download(download, group_id: int, kind: str) -> None:
    if not download.suggested_filename.lower().endswith(".csv"):
        raise ValueError("VK вернул не CSV. Проверьте формат выгрузки")
    RUNTIME.mkdir(parents=True, exist_ok=True)
    stamp = time.time_ns()
    path = RUNTIME / f"{group_id}_{kind}_{stamp}.csv"
    download.save_as(str(path))
    added, count = import_csv(path, DB, group_id, kind)
    print(f"[VK export] {group_id} {kind}: строк {count}, {'импортировано' if added else 'уже было'}.", flush=True)


def browser_context(playwright):
    PROFILE.mkdir(parents=True, exist_ok=True)
    return playwright.chromium.launch_persistent_context(
        str(PROFILE), channel="msedge", headless=False, accept_downloads=True
    )


def record(group_id: int, kind: str) -> None:
    from playwright.sync_api import sync_playwright
    steps = []
    with sync_playwright() as pw:
        context = browser_context(pw)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(f"https://vk.com/club{group_id}", wait_until="domcontentloaded")
            print("Войдите в VK в открытом окне и вернитесь на страницу нужной группы.", flush=True)
            input("Когда группа открыта, нажмите Enter здесь. Затем откройте статистику и скачайте CSV: ")
            if not vk_url(page.url):
                raise ValueError("Открыта страница вне VK")

            unsafe = []

            def receive(source, step):
                if source["page"] == page and vk_url(page.url):
                    if isinstance(step, dict) and isinstance(step.get("text"), str):
                        if not safe_step(step["text"]):
                            unsafe.append(True)
                        else:
                            steps.append({"text": step["text"], "tag": step.get("tag", "")})

            page.expose_binding("__vkExportStep", receive)
            page.add_init_script(f"({RECORDER})()")
            page.evaluate(RECORDER)
            download = page.wait_for_event("download", timeout=600_000)
            page.wait_for_timeout(500)
            if not steps or unsafe:
                raise ValueError("Сценарий пуст или содержит действие, которое нельзя повторять")
            save_download(download, group_id, kind)
            save_flow({"group_id": group_id, "kind": kind, "steps": steps})
            print("[VK export] Сценарий сохранён. Используйте относительный период в интерфейсе.", flush=True)
        finally:
            context.close()


def replay(page, flow: dict) -> None:
    group_id = int(flow["group_id"])
    if group_id <= 0 or flow["kind"] not in {"posts", "common"}:
        raise ValueError("Некорректный сценарий")
    page.goto(f"https://vk.com/club{group_id}", wait_until="domcontentloaded")
    for step in flow["steps"]:
        text = step["text"]
        if not vk_url(page.url) or not safe_step(text):
            raise ValueError("Небезопасный шаг сценария")
        matches = page.get_by_text(text, exact=True)
        matches.first.wait_for(state="visible", timeout=20000)
        visible = [matches.nth(i) for i in range(matches.count()) if matches.nth(i).is_visible()]
        if len(visible) != 1:
            raise ValueError("Элемент изменился или неоднозначен. Запишите сценарий заново")
        visible[0].click(timeout=15000)


def collect_once() -> None:
    from playwright.sync_api import sync_playwright
    flows = load_flows()
    if not flows:
        return
    with sync_playwright() as pw:
        context = browser_context(pw)
        try:
            for flow in flows:
                page = context.new_page()
                try:
                    with page.expect_download(timeout=90000) as event:
                        replay(page, flow)
                    save_download(event.value, int(flow["group_id"]), flow["kind"])
                except Exception as exc:
                    print(f"[VK export] {flow.get('group_id')} {flow.get('kind')}: "
                          f"не удалось ({type(exc).__name__}). Проверьте вход и сценарий.", flush=True)
                finally:
                    page.close()
        finally:
            context.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Автоматическая выгрузка статистики VK")
    parser.add_argument("--record", action="store_true")
    parser.add_argument("--group-id", type=int)
    parser.add_argument("--kind", choices=("posts", "common"))
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    try:
        if args.record:
            group_id, kind = args.group_id, args.kind
            if group_id is None:
                print("1 — Голос Омска, 2 — Новости Омска | Жесть")
                group_id = {"1": 133335843, "2": 76091195}.get(input("Группа: ").strip())
            if kind is None:
                print("1 — публикации, 2 — общая статистика")
                kind = {"1": "posts", "2": "common"}.get(input("Выгрузка: ").strip())
            if not group_id or group_id <= 0 or kind not in {"posts", "common"}:
                parser.error("Некорректная группа или тип выгрузки")
            record(group_id, kind)
        elif args.once:
            collect_once()
        else:
            while True:
                try:
                    collect_once()
                except Exception as exc:
                    print(f"[VK export] Ошибка запуска: {type(exc).__name__}.", flush=True)
                time.sleep(24 * 3600)
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(f"[VK export] Остановлено: {type(exc).__name__}. Проверьте настройки и вход в VK.", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
