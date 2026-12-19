#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Атомарное хранение JSON-состояния HH Scout и межпроцессная блокировка.

Модуль не знает о сети и mailbox: пути передаются явно. Запись идёт через
временный файл в том же каталоге + `os.replace` (с повторами при `OSError`),
чтение устойчиво к отсутствующему или повреждённому файлу.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from hh_config import now_local

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows dev/tests
    fcntl = None

log = logging.getLogger("hh_storage")


@dataclass(frozen=True)
class StatePaths:
    """Пути файлов состояния, которые применяются снимком (snapshot)."""

    daily_state: Path
    seen: Path
    history: Path
    config: Path


def default_backoff(attempt):
    delay = min(60.0, 2.0 * (2.0 ** max(0, attempt - 1)))
    return delay + delay * 0.04


def write_text_atomic(path, text, attempts=4, backoff=None, mode=0o644, dir_mode=None):
    """Записать текст атомарно; при OSError — повторить с backoff.

    `mode` — итоговые права файла (0o600 для секретов/токенов). `backoff` —
    callable(attempt) -> секунды; по умолчанию экспоненциальный 2→4→8... до 60 с.
    """
    path = Path(path)
    attempts = max(1, int(attempts or 1))
    wait = backoff or default_backoff
    last = None
    for attempt in range(1, attempts + 1):
        tmp = None
        try:
            if dir_mode is not None:
                path.parent.mkdir(parents=True, exist_ok=True, mode=dir_mode)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            if mode is not None:
                try:
                    os.chmod(tmp, mode)
                except OSError:
                    pass
            os.replace(tmp, path)
            return
        except OSError as exc:
            last = exc
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            if attempt < attempts:
                delay = wait(attempt)
                log.warning("запись %s: %s; повтор через %.1f c (%d/%d)",
                            path, exc, delay, attempt, attempts)
                time.sleep(delay)
    raise last


def write_json_atomic(path, value, attempts=4, backoff=None, mode=0o644, dir_mode=None):
    write_text_atomic(
        path, json.dumps(value, ensure_ascii=False, indent=2),
        attempts=attempts, backoff=backoff, mode=mode, dir_mode=dir_mode)


def read_json(path, default, attempts=3):
    """Прочитать JSON; при отсутствии/ошибке вернуть default (с ретраями)."""
    path = Path(path)
    attempts = max(1, int(attempts or 1))
    for attempt in range(1, attempts + 1):
        try:
            if not path.exists():
                return default
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            if attempt == attempts:
                log.warning("не удалось прочитать %s: %s", path, exc)
                return default
            time.sleep(0.5 * attempt)
    return default


def load_daily_state(path):
    state = read_json(path, {})
    if not isinstance(state, dict):
        state = {}
    state.setdefault("last_success_at", None)
    state.setdefault("last_status_sync_at", None)
    markers = state.get("last_seen_message_ids")
    state["last_seen_message_ids"] = markers if isinstance(markers, dict) else {}
    state.setdefault("session_alert_hash", None)
    state.setdefault("blocked_until", None)
    state.setdefault("block_count", 0)
    state.setdefault("block_alerted", False)
    return state


def load_seen(path):
    data = read_json(path, [])
    if isinstance(data, dict):
        data = data.get("ids") or []
    if not isinstance(data, list):
        return set()
    return {str(x) for x in data if str(x).isdigit()}


def load_history(path):
    data = read_json(path, {})
    if isinstance(data, dict) and isinstance(data.get("topics"), dict):
        return data
    return {"topics": {}}


def load_config(path):
    data = read_json(path, {})
    return data if isinstance(data, dict) else {}


def make_snapshot(daily_state, seen, history):
    return {
        "daily_state": daily_state,
        "seen": sorted(str(x) for x in seen),
        "history": history,
    }


def apply_state_snapshot(snapshot, paths, attempts=4, backoff=None):
    """Применить снимок состояния (daily_state/seen/history) к файлам."""
    if not isinstance(snapshot, dict) or paths is None:
        return
    if isinstance(snapshot.get("daily_state"), dict):
        write_json_atomic(paths.daily_state, snapshot["daily_state"],
                          attempts=attempts, backoff=backoff)
    if isinstance(snapshot.get("seen"), list):
        write_json_atomic(paths.seen, snapshot["seen"],
                          attempts=attempts, backoff=backoff)
    if isinstance(snapshot.get("history"), dict):
        write_json_atomic(paths.history, snapshot["history"],
                          attempts=attempts, backoff=backoff)


@contextmanager
def run_lock(lock_path):
    """Неблокирующая flock-блокировка; yield True, если захвачена."""
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fp = open(lock_path, "a+", encoding="utf-8")
    acquired = False
    try:
        if fcntl is not None:
            try:
                fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except OSError:
                acquired = False
        else:
            acquired = True  # Windows dev/tests: один процесс
        if acquired:
            try:
                fp.seek(0)
                fp.truncate()
                fp.write(f"{os.getpid()} {now_local():%Y-%m-%d %H:%M:%S}\n")
                fp.flush()
            except OSError:
                pass
        yield acquired
    finally:
        if acquired and fcntl is not None:
            try:
                fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fp.close()
