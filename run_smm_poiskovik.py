# -*- coding: utf-8 -*-
"""Один запуск: основной монитор + независимый трекер вовлечённости."""
from __future__ import annotations
import subprocess, sys, time
import importlib.util
from pathlib import Path
from src.maintenance_config import load_maintenance_config

ROOT = Path(__file__).resolve().parent
PROCESSES: list[subprocess.Popen] = []

def main() -> int:
    scripts = [ROOT / "src" / "live_monitor.py", ROOT / "src" / "smm_poiskovik_engagement_tracker.py", ROOT / "src" / "editorial_telegram_bot.py"]
    try:
        maintenance = load_maintenance_config()
    except (OSError, ValueError) as exc:
        print(f"Бот проверок не запущен: {exc}", flush=True)
        maintenance = None
    if maintenance is not None:
        scripts.append(ROOT / "src" / "maintenance_telegram_bot.py")
    else:
        print("Бот проверок отключён до настройки отдельного токена и чата.", flush=True)
    if (ROOT / "runtime" / "vk_exports" / "flows.json").exists():
        if importlib.util.find_spec("playwright") is not None:
            scripts.append(ROOT / "src" / "vk_export_automation.py")
        else:
            print("Выгрузка VK не запущена. Установите requirements-vk-export.txt.", flush=True)
    for path in scripts:
        if not path.exists():
            raise SystemExit(f"Не найден файл: {path}")
    print("Запуск СММ Поисковика: монитор + контроль вовлечённости + редакционный Telegram-бот и настроенные дополнительные боты.", flush=True)
    print("Для остановки всех процессов нажмите Ctrl+C.", flush=True)
    try:
        for path in scripts:
            PROCESSES.append(subprocess.Popen([sys.executable, str(path)], cwd=ROOT))
            time.sleep(2)
        while True:
            for process in PROCESSES:
                code = process.poll()
                if code is not None:
                    print(f"Процесс {process.args[-1]} завершился с кодом {code}. Завершился один из процессов; останавливаю все процессы, чтобы запуск оставался согласованным.", flush=True)
                    return code
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nОстанавливаю монитор, трекер и Telegram-бот...", flush=True)
        return 0
    finally:
        for process in PROCESSES:
            if process.poll() is None:
                process.terminate()
        deadline = time.time() + 10
        for process in PROCESSES:
            if process.poll() is None:
                try: process.wait(timeout=max(0.1, deadline - time.time()))
                except subprocess.TimeoutExpired: process.kill()
        print("Все процессы остановлены.", flush=True)

if __name__ == "__main__":
    raise SystemExit(main())
