"""Local Windows OCR for bounded Telegram story photos. No external service is used."""
from __future__ import annotations

import json
import os
import queue
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "windows_story_ocr.ps1"
MAX_PHOTO_BYTES = 2 * 1024 * 1024
MAX_STORY_PHOTOS = 2


class StoryOCR:
    def __init__(self) -> None:
        self.process = None
        self.lines: queue.Queue = queue.Queue()
        self.failed = False

    def _read(self, process) -> None:
        try:
            for line in process.stdout:
                self.lines.put(line)
        finally:
            self.lines.put(None)

    def _response(self, timeout: int) -> dict:
        line = self.lines.get(timeout=timeout)
        return json.loads(line) if line else {}

    def available(self) -> bool:
        if self.failed or os.name != "nt":
            return False
        if self.process is not None:
            return self.process.poll() is None
        try:
            script = SCRIPT.read_text(encoding="utf-8-sig")
            self.process = subprocess.Popen(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", bufsize=1,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            threading.Thread(target=self._read, args=(self.process,), daemon=True).start()
            if self._response(20).get("ready"):
                return True
        except (OSError, ValueError, queue.Empty):
            pass
        self.failed = True
        self.close()
        return False

    def recognize(self, data: bytes) -> str | None:
        if not data or len(data) > MAX_PHOTO_BYTES or not self.available():
            return None
        try:
            with tempfile.TemporaryDirectory(prefix="story_ocr_") as folder:
                path = Path(folder) / "photo.jpg"
                path.write_bytes(data)
                self.process.stdin.write(json.dumps(str(path), ensure_ascii=False) + "\n")
                self.process.stdin.flush()
                result = self._response(25)
                return result.get("text") if isinstance(result.get("text"), str) else None
        except (OSError, ValueError, queue.Empty):
            self.failed = True
            self.close()
            return None

    def close(self) -> None:
        if self.process is not None:
            if self.process.stdin:
                try:
                    self.process.stdin.close()
                except OSError:
                    pass
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            if self.process.stdout:
                self.process.stdout.close()
            self.process = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def photo_thumbnail(story: Any) -> str | None:
    """Select a bounded photo size; skip videos and oversized files."""
    media = getattr(story, "media", None)
    photo = getattr(media, "photo", None)
    sizes = getattr(photo, "sizes", None) or ()
    options = []
    for size in sizes:
        width, height = getattr(size, "w", 0), getattr(size, "h", 0)
        byte_size = getattr(size, "size", None) or max(getattr(size, "sizes", ()) or (0,))
        tag = getattr(size, "type", None)
        if tag and width and height and max(width, height) <= 1600 and 0 < byte_size <= MAX_PHOTO_BYTES:
            options.append((min(max(width, height), 1280), -byte_size, tag))
    return max(options)[2] if options else None
