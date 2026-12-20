#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Накопительная сводка HH Scout: порции данных от /hh до /hh и лимит размера.

Состояние окна хранится в daily_state["summary"]:
  {
    "opened_at": "YYYY-MM-DD HH:MM" | None,
    "parts": [{"file": "hh_part_....json", "at": "...", "trigger": "..."}, ...],
    "dropped": {"runs": int, "until": str | None},
  }

Каждый прогон с новыми данными сохраняет свою неизменяемую порцию JSON в
data/summary_parts/ и добавляет ссылку в конец очереди. Итоговый общий документ
каждый раз собирается заново по всем активным порциям. Если документ превышает
лимит, самые старые порции вытесняются с начала очереди (FIFO), пока документ не
уложится в лимит. Файлы порций и отчётов в архиве не удаляются.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path

log = logging.getLogger("hh_summary")

DEFAULT_MAX_BYTES = 20 * 1024 * 1024


def _int(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def empty_summary():
    return {"opened_at": None, "parts": [], "dropped": {"runs": 0, "until": None}}


def normalize_summary(value):
    if not isinstance(value, dict):
        return empty_summary()
    parts = []
    for item in value.get("parts") or []:
        if not isinstance(item, dict):
            continue
        raw_name = str(item.get("file") or "").strip()
        if not raw_name:
            continue
        name = Path(raw_name).name
        if not name or name in (".", ".."):
            continue
        trigger = str(item.get("trigger") or "").strip()
        parts.append({
            "file": name,
            "at": str(item.get("at") or ""),
            "trigger": trigger,
        })
    dropped = value.get("dropped")
    if not isinstance(dropped, dict):
        dropped = {}
    opened = str(value.get("opened_at") or "").strip() or None
    if not opened:
        for part in parts:
            if part.get("at"):
                opened = part["at"]
                break
    return {
        "opened_at": opened,
        "parts": parts,
        "dropped": {
            "runs": _int(dropped.get("runs")),
            "until": str(dropped.get("until") or "").strip() or None,
        },
    }


def add_part(summary, part_path, at, trigger="scheduled"):
    state = normalize_summary(summary)
    name = Path(str(part_path or "")).name
    if not name or name in (".", ".."):
        return state
    entry = {"file": name, "at": str(at or ""),
             "trigger": str(trigger or "")}
    state["parts"].append(entry)
    if not state["opened_at"]:
        state["opened_at"] = entry["at"] or None
    return state


def write_part(parts_dir, started, payload):
    """Атомарно записать неизменяемую порцию данных прогона."""
    parts_dir = Path(parts_dir)
    parts_dir.mkdir(parents=True, exist_ok=True)
    base = started.strftime("hh_part_%Y-%m-%d_%H%M")
    path = parts_dir / f"{base}.json"
    n = 2
    while path.exists():
        path = parts_dir / f"{base}_{n}.json"
        n += 1
    text = json.dumps(payload, ensure_ascii=False, indent=1)
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=str(parts_dir))
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(tmp, 0o644)
        except OSError:
            pass
        os.replace(tmp, path)
    except OSError:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        raise
    return path


def format_limit(max_bytes):
    mb = max_bytes / (1024 * 1024)
    if abs(mb - round(mb)) < 1e-9:
        return f"{int(round(mb))} МБ"
    return f"{mb:g} МБ"


def truncate_utf8(text, max_bytes, suffix=""):
    raw = text.encode("utf-8")
    limit = max(0, int(max_bytes))
    if len(raw) <= limit:
        return text
    suffix_raw = (suffix or "").encode("utf-8")
    if len(suffix_raw) >= limit:
        return suffix_raw[:limit].decode("utf-8", errors="ignore")
    room = limit - len(suffix_raw)
    return raw[:room].decode("utf-8", errors="ignore") + (suffix or "")


def render_window(summary, parts_dir, max_bytes, render_fn, now_text=""):
    """Загрузить активные порции и собрать общий документ через render_fn.

    render_fn(state, parts_data) -> markdown. При превышении лимита старые порции
    вытесняются с начала очереди; если одна последняя порция всё ещё не влезает,
    документ безопасно обрезается по UTF-8.
    """
    state = normalize_summary(summary)
    parts_dir = Path(parts_dir)
    max_bytes = max(1, int(max_bytes or DEFAULT_MAX_BYTES))
    loaded, kept, missing = [], [], []
    for ref in state["parts"]:
        path = parts_dir / ref["file"]
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            missing.append(ref["file"])
            log.warning("сводка: не удалось прочитать порцию %s — пропускаю", path)
            continue
        if not isinstance(data, dict):
            missing.append(ref["file"])
            log.warning("сводка: порция %s повреждена — пропускаю", path)
            continue
        kept.append(ref)
        loaded.append(data)
    state["parts"] = kept
    result = {
        "text": "",
        "summary": state,
        "parts": loaded,
        "dropped_now": [],
        "dropped_total": _int((state.get("dropped") or {}).get("runs")),
        "truncated": False,
        "missing": missing,
    }
    if not kept:
        return result
    dropped_now = []
    while True:
        text = render_fn(state, loaded)
        if len(text.encode("utf-8")) <= max_bytes:
            break
        if len(state["parts"]) > 1:
            dropped = state["parts"].pop(0)
            loaded.pop(0)
            dropped_now.append(dropped)
            dropped_state = state["dropped"]
            dropped_state["runs"] = _int(dropped_state.get("runs")) + 1
            dropped_state["until"] = dropped.get("at") or dropped_state.get("until")
            continue
        result["truncated"] = True
        text = truncate_utf8(
            text, max_bytes,
            "\n\n… (сводка обрезана по лимиту)\n")
        break
    result.update({
        "text": text,
        "summary": state,
        "parts": loaded,
        "dropped_now": dropped_now,
        "dropped_total": _int((state.get("dropped") or {}).get("runs")),
    })
    return result
