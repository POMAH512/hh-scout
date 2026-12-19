#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Накопительная сводка HH Scout: окно от /hh до /hh и ограничение размера.

Состояние окна хранится в daily_state["summary"]:
  {
    "opened_at": "YYYY-MM-DD HH:MM" | None,
    "chunks": [{"file": "hh_daily_....md", "at": "...",
                "new_search": int, "new_recs": int,
                "status_changes": int, "new_messages": int}, ...],
    "dropped": {"runs": int, "until": str | None},
  }

Каждый прогон с новыми данными добавляет свою порцию (markdown-отчёт в
data/reports/) в конец очереди. При сборке сводки проверяется её размер в
UTF-8; если он превышает лимит, старые порции выбрасываются с начала очереди
(FIFO), пока документ не уложится в лимит. Сами файлы отчётов в data/reports/
не удаляются.
"""
from __future__ import annotations

import logging
from pathlib import Path

log = logging.getLogger("hh_summary")

DEFAULT_MAX_BYTES = 20 * 1024 * 1024


def _int(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def empty_summary():
    return {"opened_at": None, "chunks": [], "dropped": {"runs": 0, "until": None}}


def normalize_summary(value):
    if not isinstance(value, dict):
        return empty_summary()
    chunks = []
    for item in value.get("chunks") or []:
        if not isinstance(item, dict):
            continue
        raw_name = str(item.get("file") or "").strip()
        if not raw_name:
            continue
        name = Path(raw_name).name
        if not name or name in (".", ".."):
            continue
        chunks.append({
            "file": name,
            "at": str(item.get("at") or ""),
            "new_search": _int(item.get("new_search")),
            "new_recs": _int(item.get("new_recs")),
            "status_changes": _int(item.get("status_changes")),
            "new_messages": _int(item.get("new_messages")),
        })
    dropped = value.get("dropped")
    if not isinstance(dropped, dict):
        dropped = {}
    opened = str(value.get("opened_at") or "").strip() or None
    if not opened and chunks:
        opened = chunks[0]["at"] or None
    return {
        "opened_at": opened,
        "chunks": chunks,
        "dropped": {
            "runs": _int(dropped.get("runs")),
            "until": str(dropped.get("until") or "").strip() or None,
        },
    }


def add_chunk(summary, report_path, at, new_search=0, new_recs=0,
              status_changes=0, new_messages=0):
    state = normalize_summary(summary)
    name = Path(str(report_path or "")).name
    if not name or name in (".", ".."):
        return state
    entry = {
        "file": name,
        "at": str(at or ""),
        "new_search": _int(new_search),
        "new_recs": _int(new_recs),
        "status_changes": _int(status_changes),
        "new_messages": _int(new_messages),
    }
    state["chunks"].append(entry)
    if not state["opened_at"]:
        state["opened_at"] = entry["at"] or None
    return state


def _format_limit(max_bytes):
    mb = max_bytes / (1024 * 1024)
    if abs(mb - round(mb)) < 1e-9:
        return f"{int(round(mb))} МБ"
    return f"{mb:g} МБ"


def _truncate_utf8(text, max_bytes, suffix=""):
    raw = text.encode("utf-8")
    limit = max(0, int(max_bytes))
    if len(raw) <= limit:
        return text
    suffix_raw = (suffix or "").encode("utf-8")
    if len(suffix_raw) >= limit:
        return suffix_raw[:limit].decode("utf-8", errors="ignore")
    room = limit - len(suffix_raw)
    return raw[:room].decode("utf-8", errors="ignore") + (suffix or "")


def _render_header(state, now_text, max_bytes, extra_notes=None):
    chunks = state.get("chunks") or []
    total_search = sum(c["new_search"] for c in chunks)
    total_recs = sum(c["new_recs"] for c in chunks)
    total_status = sum(c["status_changes"] for c in chunks)
    total_msgs = sum(c["new_messages"] for c in chunks)
    first_at = chunks[0]["at"] if chunks else (state.get("opened_at") or "—")
    last_at = chunks[-1]["at"] if chunks else "—"
    opened = state.get("opened_at") or first_at
    lines = [
        "# HH Scout — накопленная сводка",
        "",
        f"- Сформировано: {now_text or '—'}",
        (f"- Окно с: {opened}; прогонов в сводке: {len(chunks)} "
         f"({first_at} — {last_at})"),
        (f"- Новых вакансий в сводке: {total_search + total_recs} "
         f"(поиск: {total_search}, рекомендации hh.ru: {total_recs}); "
         f"изменений статусов: {total_status}; новых сообщений: {total_msgs}"),
    ]
    dropped = state.get("dropped") or {}
    if dropped.get("runs"):
        lines.append(
            f"- ⚠️ Сработал лимит {_format_limit(max_bytes)}: из сводки убраны "
            f"самые старые прогоны ({dropped['runs']} шт., до "
            f"{dropped.get('until') or '—'}). Полные отчёты сохранены в "
            "data/reports/.")
    for note in extra_notes or []:
        if note:
            lines.append(f"- {note}")
    lines += ["", "---", ""]
    return "\n".join(lines) + "\n"


def _render(state, chunk_texts, now_text, max_bytes, extra_notes=None):
    header = _render_header(state, now_text, max_bytes, extra_notes)
    body = "\n\n---\n\n".join(text.rstrip() + "\n" for text in chunk_texts)
    return header + body


def _totals(state):
    chunks = state.get("chunks") or []
    return {
        "chunks": len(chunks),
        "new_search": sum(c["new_search"] for c in chunks),
        "new_recs": sum(c["new_recs"] for c in chunks),
        "status_changes": sum(c["status_changes"] for c in chunks),
        "new_messages": sum(c["new_messages"] for c in chunks),
    }


def render_digest(summary, reports_dir, max_bytes=DEFAULT_MAX_BYTES, now_text=""):
    """Собрать накопленный markdown; старые порции вытесняются при превышении лимита."""
    state = normalize_summary(summary)
    reports_dir = Path(reports_dir)
    max_bytes = max(1, int(max_bytes or DEFAULT_MAX_BYTES))
    texts, kept, missing = [], [], []
    for chunk in state["chunks"]:
        path = reports_dir / chunk["file"]
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            missing.append(chunk["file"])
            log.warning("сводка: не найден файл отчёта %s — пропускаю", path)
            continue
        kept.append(chunk)
        texts.append(text)
    state["chunks"] = kept
    notes = []
    if missing:
        shown = ", ".join(missing[:5])
        more = f" и ещё {len(missing) - 5}" if len(missing) > 5 else ""
        notes.append(f"Не найдены файлы отчётов: {shown}{more}")
    dropped_now = []
    truncated = False

    while True:
        text = _render(state, texts, now_text, max_bytes, notes)
        if len(text.encode("utf-8")) <= max_bytes:
            break
        if len(state["chunks"]) <= 1:
            # Последняя порция сама не влезает — обрезаем её текст.
            truncated = True
            trunc_note = (f"⚠️ Отчёт обрезан по лимиту {_format_limit(max_bytes)} "
                          "(полный файл — в data/reports/).")
            header = _render_header(state, now_text, max_bytes,
                                    notes + [trunc_note])
            suffix = "\n\n… (обрезано по лимиту)\n"
            if len(header.encode("utf-8")) >= max_bytes:
                text = _truncate_utf8(header + (texts[0] if texts else ""),
                                      max_bytes)
            else:
                budget = max_bytes - len(header.encode("utf-8"))
                body = _truncate_utf8(texts[0] if texts else "", budget, suffix)
                text = header + body
            break
        dropped = state["chunks"].pop(0)
        texts.pop(0)
        dropped_now.append(dropped)
        dropped_state = state["dropped"]
        dropped_state["runs"] = _int(dropped_state.get("runs")) + 1
        dropped_state["until"] = dropped.get("at") or dropped_state.get("until")
        if not state["chunks"]:
            # Все порции выброшены (например, пустые) — закончить с пустой сводкой.
            text = _render(state, texts, now_text, max_bytes, notes)
            break

    return {
        "text": text,
        "summary": state,
        "chunks": state["chunks"],
        "dropped_now": dropped_now,
        "dropped_total": state["dropped"]["runs"],
        "truncated": truncated,
        "missing": missing,
        "totals": _totals(state),
    }
