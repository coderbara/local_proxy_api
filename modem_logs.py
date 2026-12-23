"""Rotating file logs and JSONL event history for the modem farm."""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
LOG_DIR = BASE_DIR / "logs"


def ensure_log_dir() -> Path:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    return LOG_DIR


def setup_file_logging(
    filename: str,
    max_bytes: int = 10 * 1024 * 1024,
    backup_count: int = 5,
) -> None:
    """Attach a rotating UTF-8 file handler to the root logger (idempotent)."""
    try:
        target = (ensure_log_dir() / filename).resolve()
    except OSError:
        return
    root = logging.getLogger()
    for handler in root.handlers:
        if isinstance(handler, RotatingFileHandler):
            try:
                if Path(handler.baseFilename).resolve() == target:
                    return
            except OSError:
                continue
    handler = RotatingFileHandler(
        target, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8"
    )
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s.%(msecs)03d - %(levelname)s - %(threadName)s - %(message)s",
            "%Y-%m-%d %H:%M:%S",
        )
    )
    root.addHandler(handler)
    if root.level == logging.NOTSET or root.level > logging.INFO:
        root.setLevel(logging.INFO)


def _tail_lines(path: Path, max_bytes: int = 1024 * 1024) -> list[str]:
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                prefix_cut = True
            else:
                prefix_cut = False
            raw = fh.read()
        text = raw.decode("utf-8", errors="ignore")
        lines = text.splitlines()
        if prefix_cut and lines:
            lines = lines[1:]
        return lines
    except OSError:
        return []


class EventLog:
    """Thread-safe append-only JSONL log with size-based rotation."""

    def __init__(
        self,
        filename: str = "events.jsonl",
        max_bytes: int = 10 * 1024 * 1024,
        backup_count: int = 5,
    ):
        self.path = LOG_DIR / filename
        self.max_bytes = int(max_bytes)
        self.backup_count = int(backup_count)
        self._lock = threading.Lock()

    def _rotate_if_needed(self) -> None:
        try:
            if not self.path.exists() or self.path.stat().st_size < self.max_bytes:
                return
            for index in range(self.backup_count - 1, 0, -1):
                src = Path(f"{self.path}.{index}")
                dst = Path(f"{self.path}.{index + 1}")
                if src.exists():
                    os.replace(src, dst)
            os.replace(self.path, Path(f"{self.path}.1"))
        except OSError:
            pass

    def log(self, event: str, modem_id: str | None = None, **fields: Any) -> None:
        record: dict[str, Any] = {
            "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
            "event": event,
        }
        if modem_id is not None:
            record["id"] = modem_id
        record.update(fields)
        line = json.dumps(record, ensure_ascii=False, default=str)
        with self._lock:
            try:
                ensure_log_dir()
                self._rotate_if_needed()
                with self.path.open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(line + "\n")
            except OSError as exc:
                logging.getLogger("events").warning("Cannot write event log: %s", exc)

    def read_events(
        self,
        limit: int = 200,
        modem_id: str | None = None,
        event: str | None = None,
    ) -> list[dict[str, Any]]:
        try:
            limit = max(1, min(int(limit), 2000))
        except (TypeError, ValueError):
            limit = 200
        files: list[Path] = []
        for index in range(self.backup_count, 0, -1):
            rotated = Path(f"{self.path}.{index}")
            if rotated.exists():
                files.append(rotated)
        if self.path.exists():
            files.append(self.path)
        matched: list[dict[str, Any]] = []
        for file_path in files:
            for line in _tail_lines(file_path, 1024 * 1024):
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict):
                    continue
                if modem_id is not None and entry.get("id") != modem_id:
                    continue
                if event is not None and entry.get("event") != event:
                    continue
                matched.append(entry)
        return matched[-limit:]


EVENT_LOG = EventLog()
