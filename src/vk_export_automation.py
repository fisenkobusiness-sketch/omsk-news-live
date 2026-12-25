"""Optional, local VK export recorder and replay worker. No passwords are collected."""
from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import re
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

from vk_export_store import import_csv, read_csv

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime" / "vk_exports"
FLOWS = RUNTIME / "flows.json"
PROFILE = ROOT / ".secrets" / "vk_export_browser"
DB = ROOT / "runtime" / "smm_poiskovik_engagement.sqlite3"
DOWNLOAD_WAIT_SECONDS = 100
EXPORT_INTERVAL_SECONDS = 7 * 24 * 3600
EXPORT_RETRY_SECONDS = 24 * 3600
EXPORT_SCHEDULE = RUNTIME / "schedule.json"


class DownloadFailed(RuntimeError):
    """The browser could not finish saving the download."""
FORBIDDEN = re.compile(r"удал|опубликов|отправ|заблок|выйти|вступ|покин|сохранить пароль|войти|разрешить|delete|publish|send|log out|sign in", re.I)
ALLOWED_STEP = re.compile(
    r"^(?:управление|статистика|публикации|посты|контент|общее|аудитория|"
    r"формат|данные для экспорта|сообщество|типы данных|экспортировать|"
    r"экспорт|выгрузить|выгрузка|скачать|csv|период|за (?:день|неделю|месяц|\d+ дней)|"
    r"последние \d+ дней|сегодня|вчера)(?:$|\s|[.…])", re.I
)
GROUP_NAMES = {133335843: "Голос Омска", 76091195: "Новости Омска | Жесть"}
OMSK_TZ = timezone(timedelta(hours=6))


def export_period(days: int = 30, today: date | None = None) -> tuple[date, date]:
    if not 1 <= days <= 3660:
        raise ValueError("Период должен быть от 1 до 3660 дней")
    end = today or datetime.now(OMSK_TZ).date()
    return end - timedelta(days=days - 1), end


def export_instructions(group_id: int, kind: str, days: int = 30) -> None:
    start, end = export_period(days)
    name = GROUP_NAMES.get(group_id, f"Сообщество {group_id}")
    print(f"[VK export] Группа: {name}", flush=True)
    print("[VK export] Формат: CSV (.csv).", flush=True)
    print("[VK export] Если CSV уже выбран, стрелку формата нажимать не нужно.", flush=True)
    if kind == "posts":
        print("[VK export] Данные для экспорта: Посты. Типы данных: Контент и Аудитория.", flush=True)
    else:
        print("[VK export] Данные для экспорта: Сообщество. Выберите доступные показатели "
              "охвата, просмотров и подписок.", flush=True)
    print(f"[VK export] Дата начала: {start:%d.%m.%Y}. Дата конца: {end:%d.%m.%Y} "
          f"(последние {days} дн., включая сегодня).", flush=True)
    print("[VK export] Параметры и выгрузку выполняет скрипт автоматически.", flush=True)


def safe_step(text: str) -> bool:
    return bool(text and len(text) <= 100 and not FORBIDDEN.search(text) and ALLOWED_STEP.search(text))

FINGERPRINT = r"""el => {
  const svg = el.querySelector('svg');
  let hash = 2166136261;
  for (const ch of (svg ? svg.innerHTML : '')) {
    hash ^= ch.charCodeAt(0);
    hash = Math.imul(hash, 16777619) >>> 0;
  }
  return JSON.stringify([el.tagName, el.getAttribute('role'),
    el.getAttribute('aria-label'), el.getAttribute('title'), svg ? hash : null]);
}"""

RECORDER = r"""() => {
  if (window.__vkExportRecording) return;
  window.__vkExportRecording = true;
  const fingerprint = __FINGERPRINT__;
  const selectorFor = el => {
    if (el.id && document.querySelectorAll('#' + CSS.escape(el.id)).length === 1)
      return '#' + CSS.escape(el.id);
    const parts = [];
    for (let node = el; node && node !== document.body; node = node.parentElement) {
      const tag = node.tagName.toLowerCase();
      const siblings = node.parentElement ? [...node.parentElement.children].filter(x => x.tagName === node.tagName) : [];
      parts.unshift(tag + ':nth-of-type(' + (siblings.indexOf(node) + 1) + ')');
    }
    return 'body > ' + parts.join(' > ');
  };
  let clickNumber = 0;
  document.addEventListener('click', e => {
    if (!e.isTrusted || !['vk.com','vk.ru','www.vk.com','www.vk.ru'].includes(location.hostname)) return;
    const thisClick = ++clickNumber;
    const target = e.target instanceof Element ? e.target : e.target.parentElement;
    if (!target || target.closest('input,textarea,select,[contenteditable=true]')) return;
    const el = target.closest('button,a,[role=button],[role=menuitem]') ||
      (target.closest('svg') || target).parentElement || target;
    const text = (el.innerText || '').trim().replace(/\s+/g,' ');
    if (document.body.innerText.includes('Экспорт статистики')) {
      if (text === 'Экспортировать') {
        let form = el;
        while (form.parentElement && !form.innerText.includes('Дата начала')) form = form.parentElement;
        window.__vkExportStep({text: 'Экспортировать', formText: form.innerText}).catch(() => {});
      }
      return;
    }
    const known = /^(управление|статистика|публикации|посты|контент|общее|аудитория|формат|данные для экспорта|сообщество|типы данных|экспорт|выгруз|скачать|csv|период|за |последние |сегодня|вчера)/i;
    if (text && text.length <= 100 && known.test(text)) {
      window.__vkExportStep({text, tag: el.tagName.toLowerCase()}).catch(() => {});
      return;
    }
    // The statistics export icon may have no text or accessible name.
    // Record it only when this click actually opens the export dialog.
    const dialogWasOpen = document.body.innerText.includes('Экспорт статистики');
    if (dialogWasOpen) return;
    const selector = selectorFor(el);
    const signature = fingerprint(el);
    const path = location.pathname;
    setTimeout(() => {
      if (thisClick === clickNumber && document.body.innerText.includes('Экспорт статистики') &&
          document.querySelectorAll(selector).length === 1) {
        window.__vkExportStep({action: 'open_export', selector, signature, path}).catch(() => {});
      }
    }, 500);
  }, true);
}""".replace("__FINGERPRINT__", FINGERPRINT)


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


def collection_flows(saved: list[dict]) -> list[dict]:
    """Reuse a recorded export opener for both reports and target communities."""
    flows = {(int(f["group_id"]), f["kind"]): dict(f) for f in saved
             if int(f["group_id"]) in GROUP_NAMES and f["kind"] in {"posts", "common"}}
    if not flows:
        return []
    template = next(iter(flows.values()))
    for group_id in GROUP_NAMES:
        group_template = next((f for (gid, _), f in flows.items() if gid == group_id), None)
        for kind in ("posts", "common"):
            if (group_id, kind) in flows:
                continue
            source = group_template or template
            flows[group_id, kind] = {
                **source, "group_id": group_id, "kind": kind,
                "shared_navigation": group_template is None,
            }
    return [flows[group_id, kind] for group_id in GROUP_NAMES for kind in ("posts", "common")]


def save_flow(flow: dict) -> None:
    flows = [f for f in load_flows() if (f["group_id"], f["kind"]) != (flow["group_id"], flow["kind"])]
    flows.append(flow)
    RUNTIME.mkdir(parents=True, exist_ok=True)
    temp = FLOWS.with_suffix(".tmp")
    temp.write_text(json.dumps(flows, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(FLOWS)


def save_download(download, group_id: int, kind: str, *, deadline: float | None = None,
                  directory: Path | None = None, import_file: bool = True) -> Path:
    if not download.suggested_filename.lower().endswith(".csv"):
        raise ValueError("VK вернул не CSV. Проверьте формат выгрузки")
    directory = directory or RUNTIME
    directory.mkdir(parents=True, exist_ok=True)
    stamp = time.time_ns()
    path = directory / f"{group_id}_{kind}_{stamp}.csv"
    try:
        if deadline is None:
            download.save_as(str(path))
        else:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Истекло время скачивания.")
            # Playwright's synchronous save_as has no timeout argument. Run the
            # same operation with a deadline on its own event loop.
            download._sync(asyncio.wait_for(download._impl_obj.save_as(path=str(path)), remaining))
        if not path.is_file() or path.stat().st_size == 0:
            raise DownloadFailed("CSV не появился в папке или оказался пустым.")
    except Exception as exc:
        if isinstance(exc, TimeoutError):
            try:
                download.cancel()
            except Exception:
                pass
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise DownloadFailed(f"Edge не завершил скачивание CSV. {_error_detail(exc)}") from exc
    if import_file:
        added, count = import_csv(path, DB, group_id, kind)
        print(f"[VK export] {group_id} {kind}: строк {count}, {'импортировано' if added else 'уже было'}.", flush=True)
    return path


def browser_context(playwright):
    PROFILE.mkdir(parents=True, exist_ok=True)
    return playwright.chromium.launch_persistent_context(
        str(PROFILE), channel="msedge", headless=False, accept_downloads=True,
        args=["--disable-background-timer-throttling", "--disable-renderer-backgrounding",
              "--disable-backgrounding-occluded-windows"],
    )


def setup_steps(steps: list[dict]) -> list[dict]:
    # Keep one opener. Earlier clicks may have scheduled delayed icon callbacks.
    openers = [i for i, step in enumerate(steps) if step.get("action") == "open_export"
               or step.get("text", "").casefold() in {"экспорт статистики", "экспорт"}]
    if not openers:
        raise ValueError("Кнопка открытия экспорта не распознана. Откройте окно экспорта ещё раз.")
    last = openers[-1]
    navigation = [s for s in steps[:last] if s.get("action") != "open_export"
                  and s.get("text", "").casefold() not in {"экспорт статистики", "экспорт"}]
    return navigation + [steps[last], {"text": "Экспортировать"}]


def record(group_id: int, kind: str, days: int = 30) -> None:
    from playwright.sync_api import sync_playwright
    steps = []
    export_instructions(group_id, kind, days)
    with sync_playwright() as pw:
        context = browser_context(pw)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(f"https://vk.com/club{group_id}", wait_until="domcontentloaded")
            print("Войдите в VK и откройте нужную группу.", flush=True)
            input("Когда группа открыта, нажмите Enter здесь: ")
            if not vk_url(page.url):
                raise ValueError("Открыта страница вне VK")

            def receive(source, step):
                if source["page"] != page or not vk_url(page.url) or not isinstance(step, dict):
                    return
                if step.get("action") == "open_export":
                    steps.append({key: step[key] for key in ("action", "selector", "signature", "path")})
                elif isinstance(step.get("text"), str) and safe_step(step["text"]):
                    steps.append({"text": step["text"]})

            context.expose_binding("__vkExportStep", receive)
            context.add_init_script(f"({RECORDER})()")
            page.evaluate(RECORDER)
            print("[VK export] Откройте статистику и нажмите стрелку экспорта. "
                  "Как только появится окно «Экспорт статистики», запись завершится. "
                  "Поля и кнопку экспорта нажимать не нужно.", flush=True)
            deadline = time.monotonic() + 300
            while time.monotonic() < deadline:
                page.wait_for_timeout(500)
                title = page.get_by_text("Экспорт статистики", exact=True)
                if title.count() and title.first.is_visible():
                    # Let the icon's delayed callback finish before saving.
                    page.wait_for_timeout(800)
                    flow_steps = setup_steps(steps)
                    configure_export_form(page, kind)
                    set_export_dates(page, days)
                    save_flow({"group_id": group_id, "kind": kind, "days": days, "steps": flow_steps})
                    print("[VK export] Параметры выставлены, сценарий сохранён. Проверьте выгрузку командой "
                          "python src/vk_export_automation.py --once", flush=True)
                    return
            raise TimeoutError("Окно экспорта не открыто за 5 минут")
        finally:
            context.close()


def visible_one(locator, description: str):
    visible = [locator.nth(i) for i in range(locator.count()) if locator.nth(i).is_visible()]
    if len(visible) != 1:
        raise ValueError(f"Не найден однозначный элемент «{description}». Экспорт остановлен.")
    return visible[0]


def export_form(page):
    # Prefer the dialog's accessibility role. VK may render it without one.
    dialogs = page.get_by_role("dialog").filter(has_text="Экспорт статистики")
    if dialogs.count() == 1 and dialogs.is_visible():
        return dialogs
    button = visible_one(page.get_by_text("Экспортировать", exact=True), "Экспортировать")
    return button.locator("xpath=ancestor::*[.//*[normalize-space(text())='Дата начала']][1]")


def _visible(locator):
    return [locator.nth(i) for i in range(locator.count()) if locator.nth(i).is_visible()]


def _choose_option(page, form, desired: str, current_pattern, label: str) -> None:
    # VK uses both native selects and custom dropdowns rendered outside the dialog.
    selects = form.locator("select")
    native = []
    for i in range(selects.count()):
        select = selects.nth(i)
        options = select.evaluate("el => Array.from(el.options, o => ({label: o.label, selected: o.selected}))")
        if any(o["label"].strip() == desired for o in options):
            native.append((select, options))
    if len(native) == 1:
        select, options = native[0]
        if not any(o["label"].strip() == desired and o["selected"] for o in options):
            select.select_option(label=desired, timeout=10000)
        return
    if native:
        raise ValueError(f"Не удалось однозначно определить «{label}».")
    if len(_visible(form.get_by_text(desired, exact=True))) == 1:
        return
    current = visible_one(form.get_by_text(current_pattern), label)
    pattern = re.compile(r"^\s*" + re.escape(desired) + r"\s*$", re.I)
    stage = "открытие списка"
    try:
        _open_format_list(page, current, pattern)
        stage = "поиск варианта"
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            options = _dropdown_options(page, pattern)
            if options:
                stage = "нажатие на вариант"
                _click_dropdown_option(options)
                break
            page.wait_for_timeout(200)
        else:
            raise ValueError(f"В списке «{label}» не найден вариант «{desired}».")
        stage = "подтверждение выбора"
        form.get_by_text(desired, exact=True).first.wait_for(state="visible", timeout=10000)
        visible_one(form.get_by_text(desired, exact=True), f"выбранный {desired}")
    except Exception as exc:
        raise ValueError(f"Поле «{label}», этап «{stage}»: не удалось выбрать «{desired}». "
                         "Экспорт остановлен.") from exc


def _dropdown_options(page, pattern):
    # A tab behind the modal can have the same name as a dropdown option.
    for locator in (page.get_by_role("option", name=pattern),
                    page.get_by_role("menuitem", name=pattern), page.get_by_text(pattern)):
        options = [option for option in _visible(locator) if option.evaluate("""el => {
            const r = el.getBoundingClientRect();
            const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
            return !!hit && (el.contains(hit) || (hit !== document.body && hit.contains(el)));
        }""")]
        if options:
            return options
    return []


def _click_dropdown_option(options) -> None:
    if len(options) != 1:
        raise ValueError("Вариант списка неоднозначен.")
    option = options[0]
    parent = option.locator("xpath=ancestor-or-self::*[self::button or @role='option' or @role='menuitem' or @tabindex][1]")
    target = parent if parent.count() == 1 else option
    try:
        target.click(timeout=3000)
    except Exception:
        target.evaluate("el => el.click()")


def _open_format_list(page, current, pattern) -> None:
    # Text can be covered by the select's arrow or a transparent input.
    # Locate the enclosing control before trying to open it.
    control = current.locator(
        "xpath=ancestor-or-self::*[self::button or @role='combobox' or "
        "@role='button' or @aria-haspopup or @tabindex][1]"
    )
    target = control if control.count() == 1 else current
    try:
        target.click(timeout=3000)
    except Exception:
        if _dropdown_options(page, pattern):
            return
        target.evaluate("el => el.click()")
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        if _dropdown_options(page, pattern):
            return
        page.wait_for_timeout(200)
    # Some VK controls listen for a pointer press instead of a click.
    target.evaluate("""el => {
        el.dispatchEvent(new PointerEvent('pointerdown', {bubbles: true, pointerType: 'mouse'}));
        el.dispatchEvent(new MouseEvent('mousedown', {bubbles: true}));
    }""")


def ensure_csv(page, form) -> None:
    csv = re.compile(r"^\s*CSV(?:\s*\(\s*\.csv\s*\))?\s*$", re.I)
    excel = re.compile(r"^\s*(?:Excel|XLSX?|JSON)(?:\s*\([^)]*\))?\s*$", re.I)
    if _visible(form.get_by_text(csv)):
        return
    print("[VK export] Переключаю формат на CSV.", flush=True)
    stage = "поиск списка форматов"
    try:
        selects = form.locator("select")
        for i in range(selects.count()):
            select = selects.nth(i)
            options = select.evaluate("el => Array.from(el.options, o => ({label: o.label, selected: o.selected}))")
            option = next((o for o in options if csv.fullmatch(o["label"])), None)
            if option:
                select.select_option(label=option["label"], timeout=10000)
                selected = select.evaluate("el => el.selectedOptions[0]?.label || ''")
                if not csv.fullmatch(selected):
                    raise ValueError("CSV не выбран")
                print("[VK export] Формат CSV подтверждён.", flush=True)
                return
        current = visible_one(form.get_by_text(excel), "текущий формат")
        stage = "открытие списка форматов"
        _open_format_list(page, current, csv)
        stage = "поиск CSV в открытом списке"
        deadline = time.monotonic() + 5
        options = []
        while time.monotonic() < deadline:
            options = _dropdown_options(page, csv)
            if options:
                break
            page.wait_for_timeout(200)
        if not options:
            raise ValueError("Вариант CSV не появился")
        stage = "нажатие на CSV"
        _click_dropdown_option(options)
        stage = "подтверждение выбранного CSV"
        form.get_by_text(csv).first.wait_for(state="visible", timeout=10000)
        if not _visible(form.get_by_text(csv)):
            raise ValueError("CSV не отображается в поле формата")
    except Exception as exc:
        visible_formats = []
        for name in ("Excel (.xls)", "Excel (.xlsx)", "CSV (.csv)", "CSV", "JSON"):
            try:
                if _visible(page.get_by_text(name, exact=True)):
                    visible_formats.append(name)
            except Exception:
                pass
        detail = ", ".join(visible_formats) or "не распознаны"
        raise ValueError(f"Формат CSV: сбой на этапе «{stage}». Видимые форматы: {detail}. "
                         "Экспорт остановлен.") from exc
    print("[VK export] Формат CSV подтверждён.", flush=True)


CHECKBOX_STATE = """el => {
    for (let node = el, i = 0; node && i < 6; node = node.parentElement, i++) {
        const inputs = node.querySelectorAll('input[type=checkbox]');
        if (inputs.length === 1) return inputs[0].checked;
        if (inputs.length > 1) return null;
        const control = node.matches('[role=checkbox]') ? node : node.querySelector('[role=checkbox]');
        if (control && control.hasAttribute('aria-checked')) return control.getAttribute('aria-checked') === 'true';
        const state = node.getAttribute('data-state');
        if (state === 'checked' || state === 'unchecked') return state === 'checked';
    }
    return null;
}"""


def _set_export_checkbox(page, form, label: str, checked: bool) -> None:
    caption = visible_one(form.get_by_text(label, exact=True), label)
    state = caption.evaluate(CHECKBOX_STATE)
    if state is None:
        raise ValueError(f"Не удалось прочитать галочку «{label}». Экспорт остановлен.")
    if state == checked:
        return
    def click_control():
        caption.evaluate("""el => {
            for (let n = el, i = 0; n && i < 6; n = n.parentElement, i++) {
                const controls = n.querySelectorAll('input[type=checkbox],[role=checkbox]');
                if (controls.length === 1) { controls[0].click(); return; }
                if (controls.length > 1) break;
            }
            throw new Error('Checkbox control not found');
        }""")
    try:
        caption.click(timeout=3000)
    except Exception:
        click_control()
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline:
        if caption.evaluate(CHECKBOX_STATE) == checked:
            return
        page.wait_for_timeout(100)
    click_control()
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if caption.evaluate(CHECKBOX_STATE) == checked:
            return
        page.wait_for_timeout(100)
    raise ValueError(f"Не удалось выставить «{label}». Экспорт остановлен.")


def configure_export_form(page, kind: str) -> None:
    form = export_form(page)
    if form.count() != 1:
        raise ValueError("Окно экспорта не распознано.")
    ensure_csv(page, form)
    desired = "Посты" if kind == "posts" else "Сообщество"
    _choose_option(page, form, desired, re.compile(r"^(?:Сообщество|Посты)$"), "Данные для экспорта")
    print(f"[VK export] Данные для экспорта: {desired}.", flush=True)
    required = {"Общее": kind == "common", "Контент": True, "Аудитория": True}
    for label, checked in required.items():
        _set_export_checkbox(page, form, label, checked)


CALENDAR_CONTROL = r"""({action, day}) => {
    const months = ['январь','февраль','март','апрель','май','июнь','июль',
                    'август','сентябрь','октябрь','ноябрь','декабрь'];
    const visible = el => {
        const r = el.getBoundingClientRect(), s = getComputedStyle(el);
        return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
    };
    const text = el => (el.textContent || '').trim().toLowerCase();
    const leaves = el => [...el.querySelectorAll('span,button,div,td,li,a,[role=button],[role=gridcell]')]
        .filter(n => visible(n) && ![...n.children].some(c => text(c) === text(n)));
    let found = null;
    for (const month of leaves(document).filter(n => months.includes(text(n)))) {
        let root = month.parentElement;
        for (let i = 0; root && i < 10; i++, root = root.parentElement) {
            const content = root.innerText || '', r = root.getBoundingClientRect();
            if (r.width > 900 || r.height > 900) break;
            const days = new Set(leaves(root).map(text).filter(t => /^(?:[1-9]|[12]\d|3[01])$/.test(t)));
            if (days.size >= 7 && /\b[12]\d{3}\b/.test(content)) {
                if (!found || r.width * r.height < found.area)
                    found = {root, month, area: r.width * r.height};
                break;
            }
        }
    }
    document.querySelectorAll('[data-vk-export-calendar-target]').forEach(n => n.removeAttribute('data-vk-export-calendar-target'));
    if (!found) return null;
    const {root, month} = found;
    const year = Number((root.innerText.match(/\b[12]\d{3}\b/) || [])[0]);
    const result = {month: months.indexOf(text(month)) + 1, year};
    if (action === 'inspect') return result;
    let target;
    if (action === 'day') {
        const matches = leaves(root).filter(n => {
            if (text(n) !== String(day)) return false;
            for (let p = n; p && p !== root; p = p.parentElement) {
                if (p.matches('[disabled],[aria-disabled=true]') ||
                    /disabled|outside|other.?month|adjacent|muted/i.test(p.className?.baseVal || p.className || ''))
                    return false;
            }
            return true;
        });
        if (matches.length !== 1) return {...result, error: 'day'};
        target = matches[0];
    } else {
        const mr = month.getBoundingClientRect();
        const cy = mr.y + mr.height / 2;
        const controls = [...root.querySelectorAll('button,[role=button],[tabindex],svg')]
            .filter(visible).map(n => ({n, r: n.getBoundingClientRect()}))
            .filter(({r}) => Math.abs(r.y + r.height / 2 - cy) < 20 &&
                (action === 'prev' ? r.right < mr.left : r.left > mr.right))
            .sort((a,b) => action === 'prev' ? a.r.left - b.r.left : b.r.right - a.r.right);
        if (!controls.length) return {...result, error: 'navigation'};
        target = controls[0].n;
    }
    target.setAttribute('data-vk-export-calendar-target', '1');
    return result;
}"""


def _calendar_click(page, action: str, day: int | None = None) -> None:
    args = {"action": action, "day": day}
    before = page.evaluate(CALENDAR_CONTROL, args)
    if not before or before.get("error"):
        raise ValueError(f"Элемент календаря «{action}» не найден.")
    target = page.locator('[data-vk-export-calendar-target="1"]')
    try:
        target.click(timeout=1500)
    except Exception:
        # A calendar can rerender between locating and clicking an arrow.
        current = page.evaluate(CALENDAR_CONTROL, {"action": "inspect"})
        if not current or (current["year"], current["month"]) != (before["year"], before["month"]):
            return
        marked = page.evaluate(CALENDAR_CONTROL, args)
        if not marked or marked.get("error"):
            raise ValueError(f"Элемент календаря «{action}» изменился.")
        page.evaluate("""() => {
            const el = document.querySelector('[data-vk-export-calendar-target="1"]');
            if (!el) throw new Error('Calendar target missing');
            const control = el.closest('button,[role=button],[tabindex]') || el;
            control.dispatchEvent(new MouseEvent('click', {bubbles:true, cancelable:true, view:window}));
        }""")


DATE_CALENDAR_TRIGGER = r"""el => {
    document.querySelectorAll('[data-vk-date-trigger]').forEach(n => n.removeAttribute('data-vk-date-trigger'));
    const visible = n => {
        const r = n.getBoundingClientRect(), s = getComputedStyle(n);
        return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
    };
    const field = el.getBoundingClientRect(), cy = field.y + field.height / 2;
    for (let root = el.parentElement, i = 0; root && i < 5; root = root.parentElement, i++) {
        if ([...root.querySelectorAll('input')].filter(visible).length !== 1) break;
        const nodes = [...root.querySelectorAll('button,[role=button],svg,[title],[aria-label]')]
            .filter(n => n !== el && visible(n))
            .map(n => ({n, r: n.getBoundingClientRect(),
                label: [n.getAttribute('aria-label'), n.getAttribute('title'),
                        n.getAttribute('class')?.toString()].join(' ')}))
            .filter(({r, label}) => r.width <= 40 && r.height <= 40 &&
                r.x + r.width / 2 >= field.x + field.width * .55 &&
                r.left <= field.right + 45 && Math.abs(r.y + r.height / 2 - cy) < 22 &&
                !/очист|сброс|clear|close|remove/i.test(label))
            .sort((a,b) => Number(/calendar|календар/i.test(b.label)) -
                           Number(/calendar|календар/i.test(a.label)) || a.r.left - b.r.left);
        if (nodes.length) {
            const node = nodes[0].n;
            const control = node.closest('button,[role=button]') || node;
            control.setAttribute('data-vk-date-trigger', '1');
            return true;
        }
    }
    return false;
}"""


def _open_date_calendar(page, field) -> bool:
    if not field.evaluate(DATE_CALENDAR_TRIGGER):
        return False
    trigger = page.locator('[data-vk-date-trigger="1"]')
    try:
        trigger.click(timeout=2500)
    except Exception:
        trigger.evaluate("el => el.dispatchEvent(new MouseEvent('click', {bubbles:true, cancelable:true, view:window}))")
    return True


def _calendar_set_date(page, field, value: date, label: str) -> None:
    # The calendar icon can be separate from the date input.
    opened = False
    if not page.evaluate(CALENDAR_CONTROL, {"action": "inspect"}):
        opened = _open_date_calendar(page, field)
        if not opened:
            try:
                field.click(timeout=3000)
            except Exception:
                field.evaluate("el => { el.focus(); el.click(); }")
    deadline = time.monotonic() + 10
    retry_input_at = time.monotonic() + 2 if opened else None
    state = None
    while time.monotonic() < deadline:
        state = page.evaluate(CALENDAR_CONTROL, {"action": "inspect"})
        if state:
            break
        if retry_input_at is not None and time.monotonic() >= retry_input_at:
            retry_input_at = None
            try:
                field.click(timeout=2000)
            except Exception:
                pass
        page.wait_for_timeout(200)
    if not state:
        raise ValueError(f"Календарь «{label}» не открылся или не распознан.")
    desired = (value.year, value.month)
    for _ in range(125):
        current = (state["year"], state["month"])
        if current == desired:
            break
        action = "prev" if current > desired else "next"
        _calendar_click(page, action)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            state = page.evaluate(CALENDAR_CONTROL, {"action": "inspect"})
            if state and (state["year"], state["month"]) != current:
                break
            page.wait_for_timeout(100)
        else:
            raise ValueError(f"Календарь «{label}» не сменил месяц.")
    else:
        raise ValueError(f"Слишком большой период для календаря «{label}».")
    _calendar_click(page, "day", value.day)


def _date_field(page, label: str):
    form = export_form(page)
    matches = form.get_by_label(label, exact=True)
    if not matches.count():
        caption = visible_one(form.get_by_text(label, exact=True), label)
        matches = caption.locator("xpath=ancestor::*[.//input][1]").locator("input")
    return visible_one(matches, label)


def _set_export_date(page, label: str, value: date) -> None:
    field = _date_field(page, label)
    native_date = field.get_attribute("type") == "date"
    formatted = value.isoformat() if native_date else value.strftime("%d.%m.%Y")
    if field.input_value() == formatted:
        return
    print(f"[VK export] Выставляю «{label}»: {formatted}.", flush=True)
    if field.is_editable():
        if not native_date:
            try:
                # Date masks often insert the dots themselves as digits are typed.
                field.press("Control+A", timeout=3000)
                field.press_sequentially(value.strftime("%d%m%Y"), delay=100, timeout=6000)
                field.press("Tab", timeout=3000)
                page.wait_for_timeout(250)
                if _date_field(page, label).input_value() == formatted:
                    return
            except Exception:
                pass
        try:
            field.fill(formatted, timeout=3000)
            field.press("Tab", timeout=3000)
            if _date_field(page, label).input_value() == formatted:
                return
        except Exception:
            pass
        # React date inputs can ignore a Playwright fill when their mask is active.
        # Use the native setter so React receives a genuine value change.
        try:
            field = _date_field(page, label)
            field.evaluate("""(el, value) => {
                if (!(el instanceof HTMLInputElement) || el.readOnly || el.disabled)
                    throw new Error('Date field is not editable');
                el.focus();
                const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
                setter.call(el, value);
                el.dispatchEvent(new Event('input', {bubbles:true}));
                el.dispatchEvent(new Event('change', {bubbles:true}));
                el.blur();
            }""", formatted)
            if _date_field(page, label).input_value() == formatted:
                return
        except Exception:
            pass
        # Masked date inputs sometimes accept keystrokes only.
        try:
            field = _date_field(page, label)
            field.press("Control+A", timeout=3000)
            field.press_sequentially(formatted, delay=50, timeout=5000)
            field.press("Tab", timeout=3000)
            if _date_field(page, label).input_value() == formatted:
                return
        except Exception:
            pass
    try:
        _calendar_set_date(page, _date_field(page, label), value, label)
    except ValueError as exc:
        raise ValueError(f"«{label}»: {exc} Экспорт остановлен.") from exc
    except Exception as exc:
        raise ValueError(f"Не удалось выбрать «{label}» через календарь ({type(exc).__name__}). "
                         "Экспорт остановлен.") from exc
    if _date_field(page, label).input_value() != formatted:
        raise ValueError(f"Календарь не подтвердил «{label}». Экспорт остановлен.")


def set_export_dates(page, days: int) -> None:
    start, end = export_period(days)
    for label, value in (("Дата конца", end), ("Дата начала", start)):
        try:
            _set_export_date(page, label, value)
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(f"Не удалось обработать «{label}» ({type(exc).__name__}). "
                             "Экспорт остановлен.") from exc
    # Changing one date can reset the other in the VK form.
    for label, value in (("Дата начала", start), ("Дата конца", end)):
        field = _date_field(page, label)
        expected = value.isoformat() if field.get_attribute("type") == "date" else value.strftime("%d.%m.%Y")
        if field.input_value() != expected:
            raise ValueError(f"После выбора периода «{label}» сбросилась. Экспорт остановлен.")
    print(f"[VK export] Период выставлен: {start:%d.%m.%Y} — {end:%d.%m.%Y}.", flush=True)


def _close_tab(page) -> None:
    """Do not let Edge's tab shutdown block the next export."""
    if page.is_closed():
        return
    try:
        page._sync(asyncio.wait_for(page._impl_obj.close(run_before_unload=False), 5))
    except Exception as exc:
        print(f"[VK export] Не удалось закрыть старую вкладку. {_error_detail(exc)}", flush=True)


def _dashboard_page(page, group_id: int, timeout: float = 60):
    """VK may open statistics in a new tab or navigate after the click."""
    name = GROUP_NAMES.get(group_id)
    if not name:
        raise ValueError("Неизвестное сообщество для общей настройки экспорта.")
    deadline = time.monotonic() + timeout
    saw_dashboard = False
    context = page.context
    print("[VK export] Перехожу на вкладку статистики.", flush=True)
    while time.monotonic() < deadline:
        pages = [candidate for candidate in context.pages if not candidate.is_closed()]
        ordered = ([page] if page in pages else []) + [p for p in reversed(pages) if p != page]
        for candidate in ordered:
            if candidate.is_closed() or not vk_url(candidate.url):
                continue
            if not urlparse(candidate.url).path.startswith("/groups/dashboard/"):
                continue
            saw_dashboard = True
            if _visible(candidate.get_by_text(name, exact=True)):
                return candidate
        if not pages:
            raise ValueError("Все вкладки Edge закрыты.")
        pages[-1].wait_for_timeout(250)
    if saw_dashboard:
        raise ValueError(f"Панель открылась, но название «{name}» не подтверждено.")
    raise ValueError("Панель статистики не открылась после перехода.")


def _wait_dashboard_export_icon(page, group_id: int, timeout: float = 60):
    selector = '[aria-label="sboard_authors_cabinet_export_stats"]'
    deadline = time.monotonic() + timeout
    print("[VK export] Жду загрузки кнопки экспорта статистики.", flush=True)
    while time.monotonic() < deadline:
        name = GROUP_NAMES.get(group_id)
        if (vk_url(page.url) and urlparse(page.url).path.startswith("/groups/dashboard/")
                and name and _visible(page.get_by_text(name, exact=True))):
            buttons = _visible(page.locator(selector))
            if len(buttons) == 1:
                return buttons[0]
        page.wait_for_timeout(250)
    raise ValueError("Кнопка экспорта статистики не появилась однозначно за "
                     f"{int(timeout)} сек. Проверьте доступ к статистике сообщества.")


def export_icon(page, step: dict, group_id: int | None = None, shared: bool = False):
    # VK rebuilds the toolbar and the recorded fingerprint can change between
    # reports. On a confirmed dashboard use its labelled export control.
    if (group_id in GROUP_NAMES and vk_url(page.url)
            and urlparse(page.url).path.startswith("/groups/dashboard/")):
        return _wait_dashboard_export_icon(page, group_id)
    if shared:
        # A recorded CSS path belongs to the original community. For another
        # community use only VK's labelled export control on its dashboard.
        if not vk_url(page.url) or not urlparse(page.url).path.startswith("/groups/dashboard/"):
            raise ValueError("Не открылась панель статистики сообщества.")
        return _wait_dashboard_export_icon(page, group_id)
    selector = step.get("selector", "")
    if (not vk_url(page.url) or urlparse(page.url).path != step.get("path")
            or not selector or len(selector) > 1000):
        raise ValueError("Страница экспорта изменилась. Запишите сценарий заново.")
    button = page.locator(selector)
    try:
        button.first.wait_for(state="visible", timeout=10000)
        if button.count() == 1 and button.evaluate(FINGERPRINT) == step.get("signature"):
            return button
    except Exception:
        pass
    # VK sometimes rebuilds the toolbar. Only use an explicitly labelled export
    # control as a fallback, and still verify the dialog after clicking it.
    labelled = page.locator('[aria-label="Экспорт статистики"], [title="Экспорт статистики"], '
                            '[aria-label="Экспорт"], [title="Экспорт"]')
    visible = [labelled.nth(i) for i in range(labelled.count()) if labelled.nth(i).is_visible()]
    if len(visible) == 1:
        return visible[0]
    raise ValueError("Кнопка экспорта изменилась. Запишите сценарий заново.")


def _wait_export_button(page):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        buttons = _visible(page.get_by_role("button", name="Экспортировать", exact=True))
        if not buttons:
            buttons = _visible(page.get_by_text("Экспортировать", exact=True))
        if len(buttons) == 1:
            return buttons[0]
        page.wait_for_timeout(200)
    raise ValueError("Кнопка «Экспортировать» не найдена однозначно. Экспорт остановлен.")


def _submit_export(page, flow: dict) -> None:
    configure_export_form(page, flow["kind"])
    set_export_dates(page, int(flow.get("days", 30)))
    button = _wait_export_button(page)
    print("[VK export] Нажимаю «Экспортировать».", flush=True)
    try:
        button.click(timeout=10000)
    except Exception as exc:
        raise ValueError(f"Не удалось нажать «Экспортировать» ({type(exc).__name__}).") from exc


def replay(page, flow: dict):
    group_id = int(flow["group_id"])
    if group_id <= 0 or flow["kind"] not in {"posts", "common"}:
        raise ValueError("Некорректный сценарий")
    steps = flow["steps"]
    if not steps or not steps[-1].get("text", "").casefold().startswith("экспортировать"):
        raise ValueError("В сценарии нет завершающей кнопки «Экспортировать». Запишите его заново.")
    opener = next((i for i, step in enumerate(steps) if step.get("action") == "open_export"), None)
    name = GROUP_NAMES.get(group_id)
    reuse = (opener is not None and name and vk_url(page.url)
             and urlparse(page.url).path.startswith("/groups/dashboard/")
             and bool(_visible(page.get_by_text(name, exact=True))))
    if reuse:
        title = page.get_by_text("Экспорт статистики", exact=True)
        if title.count() and title.first.is_visible() and opener == len(steps) - 2:
            _submit_export(page, flow)
            return page
        start = opener
        print("[VK export] Использую открытую панель статистики.", flush=True)
    else:
        start = 0
        try:
            page.goto(f"https://vk.com/club{group_id}", wait_until="domcontentloaded", timeout=20000)
        except Exception as exc:
            raise ValueError(f"Не удалось открыть группу ({type(exc).__name__}).") from exc
    for index in range(start, len(steps)):
        step = steps[index]
        if step.get("action") == "open_export":
            try:
                # The statistics link can open a different tab even for the
                # original community. Always follow that tab before clicking.
                previous = page
                page = _dashboard_page(page, group_id)
                if page != previous:
                    _close_tab(previous)
                button = export_icon(page, step, group_id, bool(flow.get("shared_navigation")))
                button.click(timeout=15000)
                page.get_by_text("Экспорт статистики", exact=True).first.wait_for(state="visible", timeout=15000)
            except ValueError:
                raise
            except Exception as exc:
                raise ValueError(f"Не удалось открыть окно экспорта. {_error_detail(exc)}") from exc
            continue
        text = step["text"]
        if not vk_url(page.url) or not safe_step(text):
            raise ValueError("Небезопасный шаг сценария")
        if index == len(steps) - 1:
            _submit_export(page, flow)
            continue
        matches = page.get_by_text(text, exact=True)
        matches.first.wait_for(state="visible", timeout=20000)
        visible = [matches.nth(i) for i in range(matches.count()) if matches.nth(i).is_visible()]
        if len(visible) != 1:
            raise ValueError("Элемент изменился или неоднозначен. Запишите сценарий заново")
        visible[0].click(timeout=15000)
    return page


def _reopen_export(page, flow: dict):
    """Return to the export dialog, reusing the dashboard when possible."""
    try:
        if page.is_closed() or not vk_url(page.url):
            raise ValueError("Панель закрыта.")
        title = page.get_by_text("Экспорт статистики", exact=True)
        if not (title.count() and title.first.is_visible()):
            opener = next(step for step in flow["steps"] if step.get("action") == "open_export")
            button = export_icon(page, opener, int(flow["group_id"]), bool(flow.get("shared_navigation")))
            button.click(timeout=15000)
            title.first.wait_for(state="visible", timeout=15000)
        _submit_export(page, flow)
        return page
    except Exception as exc:
        print(f"[VK export] Не удалось вернуться к окну экспорта. "
              f"Открываю статистику заново. {_error_detail(exc)}", flush=True)
        if page.is_closed():
            page = page.context.new_page()
        return replay(page, flow)


def _error_detail(exc: Exception) -> str:
    """Keep the useful first line without exposing URLs or access tokens."""
    lines = [line.strip() for line in str(exc).splitlines() if line.strip()]
    detail = lines[0] if lines else type(exc).__name__
    detail = re.sub(r"https?://[^\s]+", "[адрес скрыт]", detail, flags=re.I)
    detail = re.sub(r"(?i)(access_token|token|key|secret)\s*[:=]\s*[^\s&,]+",
                    r"\1=[скрыто]", detail)
    detail = re.sub(r"\b[A-Za-z0-9_-]{32,}\b", "[скрыто]", detail)
    return f"{type(exc).__name__}: {detail[:300]}"


def _wait_for_download(page, downloads: list, seconds: int = DOWNLOAD_WAIT_SECONDS) -> None:
    started = time.monotonic()
    deadline = started + seconds
    next_notice = started + 30
    failures = 0
    while not downloads and time.monotonic() < deadline:
        try:
            page.wait_for_timeout(500)
            failures = 0
        except Exception as exc:
            if page.is_closed():
                raise RuntimeError(f"Страница Edge закрыта. {_error_detail(exc)}") from exc
            failures += 1
            if failures >= 3:
                raise
            print(f"[VK export] Сбой ожидания, повтор {failures}/3. {_error_detail(exc)}", flush=True)
            time.sleep(1)
            continue
        now = time.monotonic()
        if not downloads and now >= next_notice:
            print(f"[VK export] VK готовит CSV, ждём {int(now - started)} из {seconds} сек.", flush=True)
            next_notice = now + 30
    if not downloads:
        raise TimeoutError(f"VK не передал файл в течение {seconds} секунд")


def _settle_downloads(page, downloads: list, quiet_seconds: float = 3) -> None:
    # VK may deliver content and audience as separate CSV downloads.
    deadline = time.monotonic() + quiet_seconds
    while time.monotonic() < deadline:
        count = len(downloads)
        page.wait_for_timeout(250)
        if len(downloads) != count:
            deadline = time.monotonic() + quiet_seconds


def _save_export_batch(downloads: list, flow: dict, deadline: float) -> None:
    """Keep one CSV per report, even if Edge reports a download more than once."""
    group_id, kind = int(flow["group_id"]), flow["kind"]
    RUNTIME.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=RUNTIME) as temporary:
        staging = Path(temporary)
        unique = {}
        for download in downloads:
            path = save_download(download, group_id, kind, deadline=deadline,
                                 directory=staging, import_file=False)
            digest = hashlib.sha256(path.read_bytes()).digest()
            unique.setdefault(digest, path)
        if not unique:
            raise DownloadFailed("CSV не появился в папке.")
        files = list(unique.values())
        output = staging / "result.csv"
        if len(files) == 1:
            files[0].replace(output)
            files = [output]
            added, count = import_csv(output, DB, group_id, kind)
            print(f"[VK export] {group_id} {kind}: строк {count}, "
                  f"{'импортировано' if added else 'уже было'}.", flush=True)
        else:
            # VK can return separate, different CSV sections. Import each
            # unchanged and retain all their columns in the single output.
            rows, columns = [], []
            for index, path in enumerate(files, 1):
                part = read_csv(path.read_bytes())
                for row in part:
                    for key in row:
                        if key not in columns:
                            columns.append(key)
                    rows.append((index, row))
                import_csv(path, DB, group_id, kind)
            source = "Источник CSV"
            while source in columns:
                source += "_"
            with output.open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=[source, *columns], delimiter=";")
                writer.writeheader()
                for index, row in rows:
                    writer.writerow({source: index, **row})
        destination = RUNTIME / f"{group_id}_{kind}.csv"
        output.replace(destination)
        print(f"[VK export] Файл сохранён: {destination.name}.", flush=True)


def _export_with_retries(page, flow: dict, downloads: list):
    """Retry only missing or canceled downloads. Configuration errors remain visible."""
    page = replay(page, flow)
    attempt = 1
    while True:
        deadline = time.monotonic() + DOWNLOAD_WAIT_SECONDS
        print(f"[VK export] Попытка скачивания {attempt}. Ожидаю CSV.", flush=True)
        try:
            _wait_for_download(page, downloads)
        except TimeoutError as exc:
            failure = exc
        else:
            _settle_downloads(page, downloads)
            try:
                _save_export_batch(downloads, flow, deadline)
                print("[VK export] Файл сохранён. Можно переходить к следующей выгрузке.", flush=True)
                return page
            except DownloadFailed as exc:
                failure = exc
        print(f"[VK export] Скачивание не завершилось. Повторяю экспорт. "
              f"{_error_detail(failure)}", flush=True)
        if isinstance(failure, DownloadFailed):
            time.sleep(3)
        downloads.clear()
        attempt += 1
        page = _reopen_export(page, flow)


def collect_once() -> bool:
    from playwright.sync_api import sync_playwright
    flows = collection_flows(load_flows())
    if not flows:
        print("[VK export] Нет сохранённых настроек. Запустите --record.", flush=True)
        return False
    success = True
    with sync_playwright() as pw:
        context = browser_context(pw)
        try:
            downloads = []
            seen_pages, seen_downloads = set(), set()

            def identity(obj):
                return getattr(getattr(obj, "_impl_obj", None), "_guid", None) or id(obj)

            def on_download(download):
                key = identity(download)
                if key not in seen_downloads:
                    seen_downloads.add(key)
                    downloads.append(download)

            def watch(tab):
                key = identity(tab)
                if key not in seen_pages:
                    seen_pages.add(key)
                    tab.on("download", on_download)

            context.on("page", watch)
            existing = list(context.pages)
            page = next((p for p in existing if p.url == "about:blank"), None) or context.new_page()
            watch(page)
            for other in existing:
                if other != page:
                    _close_tab(other)
            for index, flow in enumerate(flows, 1):
                if index > 1:
                    # Create the replacement first so Edge keeps its window.
                    previous = page
                    page = context.new_page()
                    watch(page)
                    _close_tab(previous)
                print(f"[VK export] Шаг {index} из {len(flows)}.", flush=True)
                export_instructions(int(flow["group_id"]), flow["kind"], int(flow.get("days", 30)))
                downloads.clear()
                seen_downloads.clear()
                stage = "настройка экспорта"
                try:
                    print("[VK export] Открываю статистику и выставляю параметры.", flush=True)
                    stage = "экспорт, скачивание и импорт CSV"
                    page = _export_with_retries(page, flow, downloads)
                except Exception as exc:
                    success = False
                    detail = _error_detail(exc)
                    print(f"[VK export] {flow.get('group_id')} {flow.get('kind')}: "
                          f"сбой на этапе «{stage}» — {detail}.", flush=True)
                    # Do not move to the next export if this step failed.
                    break
        finally:
            context.close()
    if success:
        from vk_export_analysis import build_report
        build_report(DB, RUNTIME / "analysis.json")
    return success


def scheduled_collect() -> None:
    """Persist successful runs across restarts; --once remains a manual override."""
    try:
        state = json.loads(EXPORT_SCHEDULE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    if not state and DB.exists():
        # Adopt an already completed recent set without opening Edge again.
        import sqlite3
        try:
            with sqlite3.connect(DB.resolve().as_uri() + "?mode=ro", uri=True) as db:
                times = db.execute("SELECT MAX(imported_at) FROM vk_export_files GROUP BY group_id,kind "
                                   "HAVING group_id IN (133335843,76091195) AND kind IN ('posts','common')").fetchall()
            if len(times) == 4:
                last = min(t[0] for t in times)
                state = {"last_success": last, "next_run": last + EXPORT_INTERVAL_SECONDS}
                RUNTIME.mkdir(parents=True, exist_ok=True)
                EXPORT_SCHEDULE.write_text(json.dumps(state), encoding="utf-8")
                from vk_export_analysis import build_report
                build_report(DB, RUNTIME / "analysis.json")
        except Exception as exc:
            print(f"[VK export] Не удалось подготовить отчёт: {_error_detail(exc)}.", flush=True)
    next_run = float(state.get("next_run") or 0)
    while True:
        delay = next_run - time.time()
        if delay > 0:
            time.sleep(min(delay, 3600))
            continue
        try:
            success = collect_once()
        except Exception as exc:
            print(f"[VK export] Ошибка сбора: {_error_detail(exc)}.", flush=True)
            success = False
        next_run = time.time() + (EXPORT_INTERVAL_SECONDS if success else EXPORT_RETRY_SECONDS)
        RUNTIME.mkdir(parents=True, exist_ok=True)
        temp = EXPORT_SCHEDULE.with_suffix(".tmp")
        temp.write_text(json.dumps({"next_run": next_run, "last_success": time.time() if success else state.get("last_success")}),
                        encoding="utf-8")
        temp.replace(EXPORT_SCHEDULE)
        state = json.loads(EXPORT_SCHEDULE.read_text(encoding="utf-8"))
        print(f"[VK export] Следующая выгрузка: {datetime.fromtimestamp(next_run):%d.%m.%Y %H:%M}.", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Автоматическая выгрузка статистики VK")
    parser.add_argument("--record", action="store_true")
    parser.add_argument("--group-id", type=int)
    parser.add_argument("--kind", choices=("posts", "common"))
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--days", type=int, default=30, help="Длина скользящего периода в днях")
    parser.add_argument("--import-file", type=Path, help="Импорт уже скачанного CSV")
    args = parser.parse_args()
    try:
        if args.import_file:
            if not args.group_id or not args.kind:
                parser.error("Для импорта нужны --group-id и --kind")
            added, count = import_csv(args.import_file, DB, args.group_id, args.kind)
            print(f"[VK export] Строк: {count}. {'Импортировано' if added else 'Уже было в базе'}.", flush=True)
        elif args.record:
            group_id, kind = args.group_id, args.kind
            if group_id is None:
                print("1 — Голос Омска, 2 — Новости Омска | Жесть")
                group_id = {"1": 133335843, "2": 76091195}.get(input("Группа: ").strip())
            if kind is None:
                print("1 — публикации, 2 — общая статистика")
                kind = {"1": "posts", "2": "common"}.get(input("Выгрузка: ").strip())
            if not group_id or group_id <= 0 or kind not in {"posts", "common"}:
                parser.error("Некорректная группа или тип выгрузки")
            record(group_id, kind, args.days)
        elif args.once:
            return 0 if collect_once() else 1
        else:
            scheduled_collect()
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(f"[VK export] Остановлено: {type(exc).__name__}. Проверьте настройки и вход в VK.", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
