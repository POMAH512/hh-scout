#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Ежедневный HH-прогон: новые вакансии, статусы откликов, сообщения.

Работает в изолированном контейнере (только прямой доступ к hh.ru).
Обмен с Telegram/внешним потребителем — через файловый mailbox:
  <mailbox>/to_hh/req-*.json   — ручной запуск (в т.ч. командой /hh из бота)
  <mailbox>/to_bot/msg-*.json  — отчёт/уведомления для отправки потребителю
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import logging
import os
import random
import re
import sys
import time
from argparse import Namespace
from datetime import datetime, timedelta
from pathlib import Path

import hh_ai
import hh_config
import hh_mailbox
import hh_scout as hs
import hh_storage
import hh_summary

log = logging.getLogger("hh_daily")

PATHS = hh_config.Paths.from_env()
CFG = hh_config.DailyConfig.from_env()

DATA_DIR = PATHS.data_dir
REPORTS_DIR = PATHS.reports_dir
SUMMARY_DIR = PATHS.data_dir / "summary_parts"
DAILY_STATE = PATHS.daily_state
PENDING = PATHS.pending
LOCK_PATH = PATHS.lock
SEEN_PATH = PATHS.seen
HISTORY_PATH = PATHS.history
CONFIG_PATH = PATHS.config
COOKIE_PATH = PATHS.cookie
TO_BOT = PATHS.to_bot
TO_HH = PATHS.to_hh
CHAT_ID = CFG.chat_id
SCHEDULE_RAW = CFG.schedule_raw
SEARCH_LIMIT = CFG.search_limit
REC_LIMIT = CFG.rec_limit  # максимум рекомендаций за прогон
REC_PAGES = CFG.rec_pages
RETRY_ATTEMPTS = CFG.retry_attempts
RETRY_BASE = CFG.retry_base
RETRY_FACTOR = CFG.retry_factor
RETRY_MAX = CFG.retry_max
BLOCK_BASE_HOURS = CFG.block_base_hours
BLOCK_MAX_HOURS = CFG.block_max_hours
SUMMARY_MAX_MB = CFG.summary_max_mb
SUMMARY_MAX_BYTES = max(1, int(SUMMARY_MAX_MB * 1024 * 1024))

TZ = hh_config.TZ
now_local = hh_config.now_local
now_naive = hh_config.now_naive
_parse_local = hh_config.parse_local


class BlockedError(Exception):
    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


class SessionError(Exception):
    pass


# --------------------------------------------------------------------------- #
# Retry / backoff
# --------------------------------------------------------------------------- #
def backoff_delay(attempt, base=None, factor=None, cap=None):
    base = RETRY_BASE if base is None else base
    factor = RETRY_FACTOR if factor is None else factor
    cap = RETRY_MAX if cap is None else cap
    delay = min(cap, base * (factor ** max(0, attempt - 1)))
    return delay + delay * random.uniform(0.0, 0.08)


def _is_block_text(msg):
    text = str(msg or "")
    return "CAPTCHA" in text or "HTTP 403" in text or "HTTP 429" in text


def _is_session_text(msg):
    low = str(msg or "").lower()
    return ("не персональные рекомендации" in low or "сессия" in low
            or "session_cookie" in low or "resume_id" in low
            or "не найден id резюме" in low)


def _classify_error(exc, json_mode=False):
    if isinstance(exc, hs.APIError):
        if exc.status in (403, 429):
            return "block", BlockedError(str(exc), getattr(exc, "retry_after", None))
        if exc.status == 401 and json_mode:
            return "session", SessionError(str(exc))
        if exc.status and (exc.status >= 500 or exc.status == 408):
            return "retry", exc
        return "fatal", exc
    if isinstance(exc, hs.ScoutError):
        msg = str(exc)
        if _is_block_text(msg):
            retry_after = None
            match = re.search(r"Retry-After:\s*(\d+)", msg)
            if match:
                retry_after = int(match.group(1))
            return "block", BlockedError(msg, retry_after=retry_after)
        if ("Не удалось подключиться" in msg or "не ответил вовремя" in msg
                or "нечитаемый ответ" in msg or "не прислал JSON" in msg
                or "не JSON" in msg):
            return "retry", exc
        if "Сессия HH недействительна" in msg:
            return "session", SessionError(msg)
        return "fatal", exc
    if isinstance(exc, (TimeoutError, OSError)):
        return "retry", exc
    return "fatal", exc


class RobustSite(hs.Site):
    """Site с ретраями (×2) на временных сбоях и стоп-краном на блокировке."""

    def __init__(self):
        super().__init__()
        self.blocked = None

    def state(self, raw):
        try:
            return hs.Site.state(self, raw)
        except hs.ScoutError as exc:
            if _is_block_text(str(exc)):
                raise BlockedError(str(exc)) from None
            raise

    def _attempt(self, fn, desc, json_mode=False):
        if self.blocked is not None:
            raise self.blocked
        last = None
        for attempt in range(1, RETRY_ATTEMPTS + 1):
            try:
                return fn()
            except BlockedError as exc:
                self.blocked = exc
                raise
            except SessionError:
                raise
            except (hs.ScoutError, hs.APIError, OSError, TimeoutError) as exc:
                kind, wrapped = _classify_error(exc, json_mode)
                if kind == "block":
                    self.blocked = wrapped
                    log.error("%s: блокировка HH — %s", desc, wrapped)
                    raise wrapped from None
                if kind == "session":
                    raise wrapped from None
                if kind == "retry":
                    last = wrapped
                    if attempt < RETRY_ATTEMPTS:
                        delay = backoff_delay(attempt)
                        log.warning("%s: временная ошибка (%s), попытка %d/%d, пауза %.1f c",
                                    desc, exc, attempt, RETRY_ATTEMPTS, delay)
                        time.sleep(delay)
                        if self.blocked is not None:
                            raise self.blocked
                        continue
                    raise hs.ScoutError(
                        f"{desc}: не удалось после {attempt} попыток: {exc}") from None
                raise wrapped from None
        if last is not None:
            raise last

    def fetch(self, url, cookie=None):
        return self._attempt(lambda: hs.Site.fetch(self, url, cookie=cookie), "GET", False)

    def fetch_json(self, url, cookie=None):
        return self._attempt(lambda: hs.Site.fetch_json(self, url, cookie=cookie),
                             "GET JSON", True)


# --------------------------------------------------------------------------- #
# Файлы, состояние, блокировка (адаптеры к hh_storage)
# --------------------------------------------------------------------------- #
def _state_paths():
    return hh_storage.StatePaths(DAILY_STATE, SEEN_PATH, HISTORY_PATH, CONFIG_PATH)


def write_text_atomic(path, text, attempts=None):
    return hh_storage.write_text_atomic(
        path, text,
        attempts=RETRY_ATTEMPTS if attempts is None else attempts,
        backoff=backoff_delay)


def write_json_atomic(path, value):
    return hh_storage.write_json_atomic(
        path, value, attempts=RETRY_ATTEMPTS, backoff=backoff_delay)


def read_json(path, default):
    return hh_storage.read_json(path, default)


def load_daily_state():
    return hh_storage.load_daily_state(DAILY_STATE)


def load_seen():
    return hh_storage.load_seen(SEEN_PATH)


def load_history():
    return hh_storage.load_history(HISTORY_PATH)


def load_config():
    return hh_storage.load_config(CONFIG_PATH)


def apply_state_snapshot(snapshot):
    hh_storage.apply_state_snapshot(
        snapshot, _state_paths(), attempts=RETRY_ATTEMPTS, backoff=backoff_delay)


def make_snapshot(daily_state, seen, history):
    return hh_storage.make_snapshot(daily_state, seen, history)


def run_lock():
    return hh_storage.run_lock(LOCK_PATH)


# --------------------------------------------------------------------------- #
# Mailbox: адаптеры к hh_mailbox (текущие пути, chat_id и снимок состояния)
# --------------------------------------------------------------------------- #
def _mailbox():
    return hh_mailbox.Mailbox(TO_BOT, TO_HH, PENDING, CHAT_ID)


def text_payload(text):
    return _mailbox().text_payload(text)


def document_payload(filename, text, caption=""):
    return _mailbox().document_payload(filename, text, caption)


def cleanup_orphan_temps():
    _mailbox().cleanup_orphan_temps()


def recover_pending():
    return _mailbox().recover_pending(apply_state_snapshot)


def deliver_batch(payloads, state_snapshot=None):
    """Атомарно доставить сообщения в to_bot; состояние применить после записи."""
    return _mailbox().deliver_batch(payloads, state_snapshot, apply_state_snapshot)


# --------------------------------------------------------------------------- #
# Вспомогательные функции дат/истории
# --------------------------------------------------------------------------- #
def _msg_id(message):
    try:
        return int(message.get("id"))
    except (TypeError, ValueError):
        return None


def _is_service_message(message):
    """Служебное событие чата HH без текста и кнопок (вход/выход участника и т.п.)."""
    text = str(message.get("text") or "").strip()
    buttons = (message.get("actions") or {}).get("text_buttons") or []
    if text or buttons:
        return False
    msg_type = str(message.get("type") or "").upper()
    return (message.get("hasContent") is False
            or msg_type in ("PARTICIPANT_JOINED", "PARTICIPANT_LEFT"))


def history_applied_ids(history):
    ids = set()
    for entry in (history.get("topics") or {}).values():
        vid = str(entry.get("vacancy_id") or "")
        if vid.isdigit():
            ids.add(vid)
    return ids


def _status_cutoff(prev_state, now_naive_dt):
    marker = _parse_local(prev_state.get("last_status_sync_at"))
    if marker is not None:
        return marker
    return now_naive_dt - timedelta(hours=24)


# --------------------------------------------------------------------------- #
# Сбор данных
# --------------------------------------------------------------------------- #
def collect_negotiations(site, cookie, prev_state, now_naive_dt):
    out = {
        "ok": False, "block_error": None, "session_error": None, "errors": [],
        "topics": [], "vacancies": {}, "chats": {}, "applied": set(),
        "status_rows": [], "status_changes": [], "new_messages": [],
        "new_chat_markers": {}, "chat_ok": {}, "next_history": None,
        "archived_vacancies": {}, "newly_archived": [], "restored_archived": [],
    }
    try:
        raw = site.fetch("https://hh.ru/applicant/negotiations", cookie=cookie)
        state = site.state(raw)
    except BlockedError as exc:
        out["block_error"] = exc
        return out
    except SessionError as exc:
        out["session_error"] = str(exc)
        return out
    except hs.ScoutError as exc:
        msg = str(exc)
        if _is_block_text(msg):
            out["block_error"] = BlockedError(msg)
        elif "Неожиданный формат страницы" in msg:
            out["session_error"] = (
                "hh.ru вернул страницу без данных откликов (вероятно, сессия истекла).")
        elif _is_session_text(msg):
            out["session_error"] = msg
        else:
            out["errors"].append(f"Отклики/переписка: {msg}")
        return out
    negotiations = state.get("applicantNegotiations")
    if not isinstance(negotiations, dict):
        out["session_error"] = (
            "hh.ru не вернул список откликов (сессия истекла или изменился формат).")
        return out
    topics = negotiations.get("topicList") or []
    vacancies = {}
    for item in (state.get("vacanciesShort") or {}).get("vacanciesList") or []:
        vacancies[str(item.get("vacancyId"))] = item
    chats, chat_ok = {}, {}
    for topic in topics:
        chat_id = topic.get("chatId")
        if not chat_id:
            continue
        cid = str(chat_id)
        try:
            chats[cid] = hs.fetch_chat_data(
                site, cookie, cid,
                expected_count=int(topic.get("conversationMessagesCount") or 0))
            chat = chats[cid].get("chat") if isinstance(chats[cid], dict) else None
            chat_ok[cid] = isinstance(chat, dict) and not chats[cid].get("error")
        except BlockedError as exc:
            out["block_error"] = exc
            out["errors"].append(f"Переписка прервана: {exc}")
            break
        except SessionError as exc:
            out["session_error"] = str(exc)
            chats[cid] = {"error": str(exc)}
            chat_ok[cid] = False
            break
        except hs.APIError as exc:
            if exc.status == 401:
                out["session_error"] = str(exc)
                chats[cid] = {"error": str(exc)}
                chat_ok[cid] = False
                break
            out["errors"].append(f"Чат {cid}: {exc}")
            chats[cid] = {"error": str(exc)}
            chat_ok[cid] = False
        except hs.ScoutError as exc:
            msg = str(exc)
            if _is_block_text(msg):
                out["block_error"] = BlockedError(msg)
                out["errors"].append(f"Переписка прервана: {msg}")
                break
            if "Сессия HH недействительна" in msg:
                out["session_error"] = msg
                chats[cid] = {"error": msg}
                chat_ok[cid] = False
                break
            out["errors"].append(f"Чат {cid}: {msg}")
            chats[cid] = {"error": msg}
            chat_ok[cid] = False
    out["ok"] = True
    out["topics"] = topics
    out["vacancies"] = vacancies
    out["chats"] = chats
    out["chat_ok"] = chat_ok
    for topic in topics:
        vid = str(topic.get("vacancyId") or "")
        if vid.isdigit():
            out["applied"].add(vid)
    # --- проверка архива вакансий, на которые есть отклики ---
    prev_archived = prev_state.get("archived_vacancies")
    archived_now = {}
    if isinstance(prev_archived, dict):
        for key, value in prev_archived.items():
            key = str(key)
            if key.isdigit():
                archived_now[key] = str(value or "")
    archive_time = now_naive_dt.strftime("%Y-%m-%d %H:%M")
    newly_archived = []
    restored_archived = []
    check_vids = []
    for topic in topics:
        vid = str(topic.get("vacancyId") or "")
        if vid.isdigit() and vid not in check_vids:
            check_vids.append(vid)
    # Топик мог пропасть из topicList HH (например, вакансия ушла в архив):
    # сохраняем его из истории, чтобы строка не исчезала из таблицы молча.
    current_vids = set(check_vids)
    history_snapshot = load_history()
    missing_history = []
    for key, entry in (history_snapshot.get("topics") or {}).items():
        if not isinstance(entry, dict):
            continue
        vid = str(entry.get("vacancy_id") or "")
        if not vid.isdigit() or vid in current_vids:
            continue
        missing_history.append((str(key), vid, entry))
    for _key, vid, _entry in missing_history:
        if vid not in check_vids:
            check_vids.append(vid)
    if out.get("block_error") is None and not out.get("session_error"):
        for vid in check_vids:
            try:
                flag = hs.vacancy_archived(site, vid, cookie=cookie)
            except BlockedError as exc:
                out["block_error"] = exc
                out["errors"].append(f"Проверка архива {vid}: {exc}")
                break
            except SessionError as exc:
                out["session_error"] = out["session_error"] or str(exc)
                out["errors"].append(f"Проверка архива {vid}: {exc}")
                break
            except hs.APIError as exc:
                out["errors"].append(f"Проверка архива {vid}: {exc}")
                break
            except Exception as exc:  # noqa: BLE001 — проверка архива не должна ломать отчёт
                msg = str(exc)
                if _is_block_text(msg):
                    out["block_error"] = BlockedError(msg)
                out["errors"].append(f"Проверка архива {vid}: {msg}")
                break
            if flag is True:
                if vid not in archived_now:
                    archived_now[vid] = archive_time
                    newly_archived.append(vid)
                    log.info("архив: вакансия %s в архиве", vid)
            elif flag is False:
                if vid in archived_now:
                    archived_now.pop(vid, None)
                    restored_archived.append(vid)
                    log.info("архив: вакансия %s больше не в архиве", vid)
            elif flag == "forbidden":
                log.info("архив: вакансия %s — доступ ограничен работодателем", vid)
            elif flag is None:
                out["errors"].append(f"Проверка архива {vid}: статус не определён")
    out["archived_vacancies"] = archived_now
    out["newly_archived"] = newly_archived
    out["restored_archived"] = restored_archived
    prev_markers = prev_state.get("last_seen_message_ids") or {}
    for topic in topics:
        vid = str(topic.get("vacancyId") or "")
        vacancy = vacancies.get(vid) or {}
        title = vacancy.get("name") or "Вакансия"
        company = (vacancy.get("company") or {}).get("name") or "—"
        cid = str(topic.get("chatId") or "")
        chat_data = chats.get(cid) if cid else None
        chat = (chat_data.get("chat")
                if isinstance(chat_data, dict) and not chat_data.get("error") else None)
        messages = ((chat.get("messages") or {}).get("items") or []
                    if isinstance(chat, dict) else [])
        current = chat.get("currentParticipantId") if isinstance(chat, dict) else None
        last_other = None
        for message in messages:
            if str(message.get("participantId")) == str(current):
                continue
            if _is_service_message(message):
                continue
            last_other = message
        if isinstance(chat, dict):
            if last_other:
                author = (last_other.get("participantDisplay") or {}).get("name") or "Работодатель"
                snippet = " ".join(str(last_other.get("text") or "").split())
                if len(snippet) > 90:
                    snippet = snippet[:87].rstrip() + "…"
                last_reply = f"{hs.fmt_dt(last_other.get('creationTime'))} — {author}: {snippet}"
            else:
                last_reply = "ответа пока нет"
        elif cid and not chat_ok.get(cid, False):
            last_reply = "⚠️ чат не проверен"
        else:
            last_reply = "—"
        hh_status = hs.negotiation_state(topic)
        archived = vid in archived_now
        has_reply = last_other is not None
        reply_checked = bool(chat_ok.get(cid, False)) if cid else True
        out["status_rows"].append({
            "vid": vid, "title": title, "company": company, "vacancy": vacancy,
            "topic": topic,
            "status": hh_status,
            "status_label": hs.negotiation_display_status(
                topic, archived, has_reply=has_reply,
                reply_checked=reply_checked),
            "archived": archived,
            "has_reply": has_reply,
            "reply_checked": reply_checked,
            "last_reply": last_reply,
        })
        if isinstance(chat, dict):
            try:
                marker = prev_markers.get(cid)
                marker_val = int(marker) if marker is not None else None
            except (TypeError, ValueError):
                marker_val = None
            ids = []
            for message in messages:
                mid = _msg_id(message)
                if mid is not None:
                    ids.append(mid)
                if str(message.get("participantId")) == str(current):
                    continue
                if marker_val is not None and (mid is None or mid <= marker_val):
                    continue
                buttons = (message.get("actions") or {}).get("text_buttons") or []
                text = str(message.get("text") or "").strip()
                # Служебные события чата (вход/выход участника и т.п.) без текста
                # и кнопок не показываем как сообщения, но id маркера учитываем.
                if _is_service_message(message):
                    continue
                out["new_messages"].append({
                    "id": mid,
                    "time": hs.fmt_dt(message.get("creationTime")),
                    "author": hs.negotiation_author(message, current),
                    "text": text,
                    "buttons": [str(b.get("text")) for b in buttons if b.get("text")],
                    "vid": vid, "title": title, "company": company,
                })
            if ids:
                out["new_chat_markers"][cid] = max(ids)
    for key, vid, entry in missing_history:
        events = [event for event in (entry.get("events") or [])
                  if isinstance(event, dict)]
        last_event = {}
        for event in reversed(events):
            if event.get("code") != "ARCHIVED":
                last_event = event
                break
        code = str(last_event.get("code") or "")
        pseudo_topic = {"lastState": "", "discardReason": None}
        if code.startswith("DISCARD:"):
            pseudo_topic["lastState"] = "DISCARD"
            pseudo_topic["discardReason"] = code.split(":", 1)[1] or None
        elif code:
            pseudo_topic["lastState"] = code
        first_time = events[0].get("time") if events else ""
        vacancy = vacancies.get(vid) or {}
        title = entry.get("title") or vacancy.get("name") or "Вакансия"
        company = (entry.get("company")
                   or ((vacancy.get("company") or {}).get("name")) or "—")
        archived = vid in archived_now
        note = ("⚠️ отклик отсутствует в списке HH (вакансия в архиве)"
                if archived else "⚠️ отклик отсутствует в списке HH")
        out["applied"].add(vid)
        out["status_rows"].append({
            "vid": vid, "title": title, "company": company, "vacancy": vacancy,
            "topic": {"creationTime": first_time},
            "status": hs.negotiation_state(pseudo_topic),
            "status_label": hs.negotiation_display_status(
                pseudo_topic, archived, has_reply=False, reply_checked=False),
            "archived": archived,
            "has_reply": False,
            "reply_checked": False,
            "last_reply": note,
        })
    bundle = {
        "fetched_at": now_naive_dt.strftime("%Y-%m-%d %H:%M"),
        "topics": topics, "vacancies": vacancies, "chats": chats,
    }
    new_history = hs.update_negotiation_history(bundle, persist=False)
    if newly_archived:
        newly_set = set(newly_archived)
        for entry in (new_history.get("topics") or {}).values():
            if not isinstance(entry, dict):
                continue
            vid = str(entry.get("vacancy_id") or "")
            if vid not in newly_set:
                continue
            events = entry.setdefault("events", [])
            if not any(isinstance(ev, dict) and ev.get("code") == "ARCHIVED"
                       for ev in events):
                events.append({"time": archive_time,
                               "status": "Вакансия в архиве",
                               "code": "ARCHIVED"})
    out["next_history"] = new_history
    cutoff = _status_cutoff(prev_state, now_naive_dt)
    changes = []
    for entry in (new_history.get("topics") or {}).values():
        vid = str(entry.get("vacancy_id") or "")
        title = entry.get("title") or "Вакансия"
        company = entry.get("company") or "—"
        for event in entry.get("events") or []:
            event_dt = _parse_local(event.get("time"))
            if event_dt is None or event_dt <= cutoff:
                continue
            changes.append({
                "time": event.get("time") or "—", "vid": vid,
                "title": title, "company": company,
                "status": event.get("status") or "—",
                "code": event.get("code") or "—",
            })
    changes.sort(key=lambda item: item["time"])
    out["status_changes"] = changes
    return out


def collect_search(site, seen, applied, limit):
    out = {"vacancies": [], "ids": set(), "errors": [],
           "block_error": None, "session_error": None}
    args = Namespace(remote_only=False)
    candidates, seen_ids = [], set()
    for query in hs.DEFAULT_QUERIES:
        field = hs.query_search_field(query)
        try:
            items, _paging = site.search_page(query, "113", False, 0, search_field=field)
        except BlockedError as exc:
            out["block_error"] = exc
            out["errors"].append(f"Поиск прерван: {exc}")
            break
        except SessionError as exc:
            out["session_error"] = str(exc)
            break
        except Exception as exc:  # noqa: BLE001 — один запрос не валит остальные
            if _is_block_text(str(exc)):
                out["block_error"] = BlockedError(str(exc))
                out["errors"].append(f"Поиск прерван: {exc}")
                break
            out["errors"].append(f"Поиск «{query}»: {exc}")
            log.warning("поиск «%s»: %s", query, exc)
            continue
        for item in items:
            vid = str(item.get("vacancyId") or "")
            if not vid.isdigit() or vid in seen_ids:
                continue
            if vid in seen or vid in applied:
                continue
            if not hs.site_item_allowed(item, args):
                continue
            seen_ids.add(vid)
            candidates.append({
                "id": vid,
                "name": item.get("name") or "",
                "published_ts": hs.site_publication_ts(item),
            })
    # Очередь: группа role_priority, внутри группы — свежие публикации первыми.
    # Регион работодателя не понижает удалённые вакансии.
    ordered = sorted(candidates, key=lambda item: (
        hs.role_priority(item.get("name")), -item.get("published_ts", 0)))
    for item in ordered:
        if len(out["vacancies"]) >= limit or out["block_error"]:
            break
        vid = item["id"]
        if vid in out["ids"]:
            continue
        try:
            vacancy = site.vacancy(vid)
        except BlockedError as exc:
            out["block_error"] = exc
            out["errors"].append(f"Карточка {vid}: {exc}")
            break
        except SessionError as exc:
            out["session_error"] = str(exc)
            break
        except hs.APIError as exc:
            if exc.status == 404:
                continue
            out["errors"].append(f"Карточка {vid}: {exc}")
            continue
        except hs.VacancyForbidden:
            log.info("поиск: вакансия %s закрыта для просмотра — пропускаю", vid)
            continue
        except Exception as exc:  # noqa: BLE001
            if _is_block_text(str(exc)):
                out["block_error"] = BlockedError(str(exc))
                out["errors"].append(f"Карточка {vid}: {exc}")
                break
            out["errors"].append(f"Карточка {vid}: {exc}")
            continue
        if vacancy.get("archived"):
            continue
        if not hs.vacancy_allowed(vacancy):
            continue
        out["ids"].add(vid)
        out["vacancies"].append(vacancy)
    return out


def collect_recommendations(site, cookie, resume_id, seen, applied,
                            already_ids, limit):
    out = {"vacancies": [], "ids": set(), "errors": [],
           "block_error": None, "session_error": None}
    try:
        items = hs.load_live_recommendations(site, cookie, resume_id, REC_PAGES)
    except BlockedError as exc:
        out["block_error"] = exc
        out["errors"].append(f"Рекомендации прерваны: {exc}")
        return out
    except SessionError as exc:
        out["session_error"] = str(exc)
        return out
    except hs.ScoutError as exc:
        msg = str(exc)
        if _is_block_text(msg):
            out["block_error"] = BlockedError(msg)
            out["errors"].append(f"Рекомендации прерваны: {msg}")
        elif _is_session_text(msg):
            out["session_error"] = msg
        else:
            out["errors"].append(f"Рекомендации: {msg}")
        return out
    for item in items:
        if out["block_error"]:
            break
        if limit and len(out["vacancies"]) >= limit:
            break
        vid = str(item.get("id") or "")
        if not vid.isdigit() or vid in seen or vid in applied:
            continue
        if vid in already_ids or vid in out["ids"]:
            continue
        try:
            vacancy = site.vacancy(vid)
        except BlockedError as exc:
            out["block_error"] = exc
            out["errors"].append(f"Рекомендации прерваны: {exc}")
            break
        except SessionError as exc:
            out["session_error"] = str(exc)
            break
        except hs.APIError as exc:
            if exc.status == 404:
                continue
            out["errors"].append(f"Карточка рекомендации {vid}: {exc}")
            continue
        except hs.VacancyForbidden:
            log.info("рекомендации: вакансия %s закрыта для просмотра — пропускаю", vid)
            continue
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            if _is_block_text(msg):
                out["block_error"] = BlockedError(msg)
                out["errors"].append(f"Рекомендации прерваны: {msg}")
                break
            out["errors"].append(f"Карточка рекомендации {vid}: {msg}")
            continue
        out["ids"].add(vid)
        out["vacancies"].append(vacancy)
    return out


# --------------------------------------------------------------------------- #
# Отчёт
# --------------------------------------------------------------------------- #
def _md_cell(value):
    return " ".join(str(value or "").split()).replace("|", "\\|")


def _quote(text):
    text = str(text or "").strip()
    if not text:
        return "> *(без текста)*"
    return "\n".join("> " + line if line else ">" for line in text.splitlines())


def build_report(result, started, trigger, partial, errors, session_error,
                 block_error, status_rows, status_changes, new_messages,
                 chats_ok, topics_count, negotiations_ok,
                 report_title=None, header_lines=None, changes_heading=None):
    lines = []
    title_date = started.strftime("%Y-%m-%d %H:%M")
    trig_ru = "ручной (/hh)" if trigger == "manual" else "плановый"
    title = report_title or f"HH Daily — {title_date} (МСК)"
    if header_lines is None:
        lines += [f"# {title}", "",
                  f"- Прогон: {started:%Y-%m-%d %H:%M:%S} (МСК), {trig_ru}",
                  f"- Новых вакансий: {len(result['new_search']) + len(result['new_recs'])}"
                  f" (поиск: {len(result['new_search'])}, рекомендации HH: {len(result['new_recs'])})",
                  f"- Изменений статусов: {len(status_changes)}",
                  f"- Новых сообщений: {len(new_messages)}"]
        if partial:
            lines.append("- ⚠️ Прогон частичный — см. раздел «Ошибки и предупреждения» ниже.")
    else:
        lines.append(f"# {title}")
        lines.append("")
        lines.extend(str(line) for line in header_lines)
    lines.append("")
    lines.append("## Новые вакансии")
    lines.append("")
    if not result["new_search"] and not result["new_recs"]:
        lines.append("Новых вакансий нет.")
        lines.append("")
    index = 1
    if result["new_search"]:
        lines.append("### Обычный поиск HH")
        lines.append("")
        for vacancy in result["new_search"]:
            lines.append(hs.vacancy_section(
                vacancy, index, "обычный поиск HH (сайт, без API)"))
            index += 1
    if result["new_recs"]:
        lines.append("### Персональные рекомендации HH")
        lines.append("")
        for vacancy in result["new_recs"]:
            lines.append(hs.vacancy_section(
                vacancy, index,
                "персональные рекомендации HH (живой запрос, без жёстких фильтров)"))
            index += 1
    lines.append("")
    lines.append("## Текущие статусы откликов")
    lines.append("")
    if not negotiations_ok:
        lines.append("⚠️ Не проверено: не удалось получить список откликов"
                     + (f" ({session_error})" if session_error else "") + ".")
        lines.append("")
    elif not status_rows:
        lines.append("Откликов нет.")
        lines.append("")
    else:
        lines.append("| № | Вакансия | Компания | Зарплата | Формат | Отклик | Статус | Архив | Последний ответ |")
        lines.append("|---|---|---|---|---|---|---|---|---|")
        for idx, row in enumerate(status_rows, 1):
            vacancy = row.get("vacancy") or {}
            topic = row.get("topic") or {}
            vid = row.get("vid") or ""
            link = f"[{_md_cell(row.get('title'))}](https://hh.ru/vacancy/{vid})"
            reply = _md_cell(row.get("last_reply") or "—")
            status_label = row.get("status_label")
            if status_label is None:
                status_label = row.get("status") or ""
            archive_mark = "архив" if row.get("archived") else "—"
            lines.append(
                f"| {idx} | {link} | {_md_cell(row.get('company'))} | "
                f"{_md_cell(hs.negotiation_salary(vacancy))} | "
                f"{_md_cell(hs.negotiation_formats(vacancy))} | "
                f"{hs.fmt_dt(topic.get('creationTime'))} | "
                f"{_md_cell(status_label)} | {archive_mark} | {reply} |")
        lines.append("")
    lines.append(f"## {changes_heading or 'Изменения статусов за сутки'}")
    lines.append("")
    if not negotiations_ok:
        lines.append("⚠️ Не проверено: список откликов недоступен.")
        lines.append("")
    elif not status_changes:
        lines.append("Изменений статусов нет.")
        lines.append("")
    else:
        lines.append("| Когда | Вакансия | Компания | Статус | Код |")
        lines.append("|---|---|---|---|---|")
        for ch in status_changes:
            vid = ch.get("vid") or ""
            link = (f"[{_md_cell(ch.get('title'))}](https://hh.ru/vacancy/{vid})"
                    if vid else _md_cell(ch.get("title")))
            lines.append(f"| {_md_cell(ch.get('time'))} | {link} | "
                         f"{_md_cell(ch.get('company'))} | {_md_cell(ch.get('status'))} | "
                         f"`{_md_cell(ch.get('code'))}` |")
        lines.append("")
    lines.append("## Новые сообщения работодателей")
    lines.append("")
    failed_chats = [cid for cid, ok in (chats_ok or {}).items() if not ok]
    if not negotiations_ok:
        lines.append("⚠️ Не проверено: переписка недоступна.")
        lines.append("")
    elif not new_messages:
        if failed_chats:
            lines.append("В успешно проверенных чатах новых сообщений нет. "
                         "Не проверены чаты: " + ", ".join(failed_chats) + ".")
        else:
            lines.append("Новых сообщений нет.")
        lines.append("")
    else:
        grouped = {}
        for msg in new_messages:
            key = (msg.get("vid"), msg.get("title"), msg.get("company"))
            grouped.setdefault(key, []).append(msg)
        for (vid, title, company), msgs in grouped.items():
            link = (f"[{title}](https://hh.ru/vacancy/{vid})" if vid else title)
            lines.append(f"### {link} — {company}")
            lines.append("")
            for msg in msgs:
                lines.append(f"**{msg.get('time')} — {msg.get('author')}:**")
                lines.append("")
                lines.append(_quote(msg.get("text")))
                if msg.get("buttons"):
                    lines.append("")
                    lines.append("*Варианты ответа: " + " / ".join(msg["buttons"]) + "*")
                lines.append("")
        if failed_chats:
            lines.append("⚠️ Не проверены чаты: " + ", ".join(failed_chats) + ".")
            lines.append("")
    if errors:
        lines.append("## Ошибки и предупреждения")
        lines.append("")
        for err in errors:
            lines.append(f"- {err}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def attach_ai_section(report_text, result, skip_reason=None, resume_block_callback=None):
    """Дописать «Рекомендации ИИ» в конец отчёта; ошибки ИИ не ломают основной отчёт."""
    if not hh_ai.enabled():
        return report_text
    try:
        vacancies = (list(result.get("new_search") or [])
                     + list(result.get("new_recs") or []))
        kwargs = {}
        if skip_reason is not None:
            kwargs["resume_skip_reason"] = skip_reason
        if resume_block_callback is not None:
            kwargs["resume_block_callback"] = resume_block_callback
        if not kwargs:
            return hh_ai.append_to_report(report_text, vacancies)
        return hh_ai.append_to_report(report_text, vacancies, **kwargs)
    except Exception as exc:  # noqa: BLE001
        log.exception("ИИ-анализ: непредвиденная ошибка: %s", exc)
        try:
            return (report_text.rstrip() + "\n\n"
                    + hh_ai.error_section(f"внутренняя ошибка: {exc}") + "\n")
        except Exception:
            return report_text


def attach_ai_data(vacancies, skip_reason=None, resume_block_callback=None):
    """Структурированный ИИ-анализ свежих вакансий для накопительной сводки."""
    if not hh_ai.enabled():
        return {"enabled": False}
    try:
        return hh_ai.analyze_report_part(
            vacancies, resume_skip_reason=skip_reason,
            resume_block_callback=resume_block_callback)
    except Exception as exc:  # noqa: BLE001
        log.exception("ИИ-анализ: непредвиденная ошибка: %s", exc)
        return {
            "enabled": True,
            "provider": "",
            "model": "",
            "status": "error",
            "reason": f"внутренняя ошибка: {exc}",
            "total": len(vacancies or []),
            "analyzed": 0,
            "recommendations": [],
            "notes": [],
            "diagnostics": [],
            "errors": [],
        }


def _vacancy_id(vacancy):
    if isinstance(vacancy, dict):
        return str(vacancy.get("id") or "")
    return ""


# --------------------------------------------------------------------------- #
# Очередь повторного ИИ-анализа пропущенных вакансий
# --------------------------------------------------------------------------- #
def _normalize_ai_pending(value):
    out, seen = [], set()
    for item in value if isinstance(value, list) else []:
        if not isinstance(item, dict):
            continue
        part = Path(str(item.get("part") or "")).name
        vid = str(item.get("vacancy_id") or "")
        if not part or not vid.isdigit() or (part, vid) in seen:
            continue
        seen.add((part, vid))
        try:
            attempts = max(0, int(item.get("attempts") or 0))
        except (TypeError, ValueError):
            attempts = 0
        out.append({
            "part": part,
            "vacancy_id": vid,
            "attempts": attempts,
            "last_error": str(item.get("last_error") or "")[:500],
            "added_at": str(item.get("added_at") or ""),
        })
    return out


def _part_vacancies(part_data):
    vacs, seen = [], set()
    for key in ("new_search", "new_recs"):
        for item in (part_data.get(key) if isinstance(part_data, dict) else []) or []:
            if not isinstance(item, dict):
                continue
            vid = str(item.get("id") or "")
            if not vid.isdigit() or vid in seen:
                continue
            seen.add(vid)
            vacs.append(item)
    return vacs


def _ai_part_progress(part_data):
    """Вернуть (все_id, проанализированные_id, необработанные_id) порции."""
    vacs = _part_vacancies(part_data)
    ids = [str(v.get("id")) for v in vacs]
    ai = part_data.get("ai") if isinstance(part_data, dict) else None
    if not isinstance(ai, dict) or not ai.get("enabled"):
        return ids, [], []
    raw = ai.get("analyzed_ids")
    if isinstance(raw, list):
        analyzed = []
        for item in raw:
            vid = str(item)
            if vid in ids and vid not in analyzed:
                analyzed.append(vid)
    else:
        try:
            count = int(ai.get("analyzed") or 0)
        except (TypeError, ValueError):
            count = 0
        count = max(0, min(len(ids), count))
        analyzed = ids[:count] if ai.get("status") == "analyzed" else []
    analyzed_set = set(analyzed)
    return ids, analyzed, [vid for vid in ids if vid not in analyzed_set]


def _discover_ai_pending(next_state):
    pending = _normalize_ai_pending(next_state.get("ai_pending"))
    known = {(item["part"], item["vacancy_id"]) for item in pending}
    summary = hh_summary.normalize_summary(next_state.get("summary"))
    added = 0
    for ref in summary.get("parts") or []:
        name = Path(str(ref.get("file") or "")).name
        if not name:
            continue
        path = SUMMARY_DIR / name
        data = read_json(path, {})
        if not isinstance(data, dict):
            continue
        _ids, _analyzed, unprocessed = _ai_part_progress(data)
        for vid in unprocessed:
            key = (name, vid)
            if key in known:
                continue
            known.add(key)
            pending.append({"part": name, "vacancy_id": vid, "attempts": 0,
                            "last_error": "", "added_at": ""})
            added += 1
    if added:
        log.info("ИИ-очередь: найдено пропущенных вакансий в порциях: %d", added)
    return pending


def _analysis_processed_ids(ai_part, candidate_ids):
    if not isinstance(ai_part, dict):
        return []
    raw = ai_part.get("analyzed_ids")
    if isinstance(raw, list):
        aset = {str(x) for x in raw}
    else:
        try:
            count = int(ai_part.get("analyzed") or 0)
        except (TypeError, ValueError):
            count = 0
        count = max(0, min(len(candidate_ids), count))
        aset = set(candidate_ids[:count]) if ai_part.get("status") == "analyzed" else set()
    return [vid for vid in candidate_ids if vid in aset]


def _recover_ai_pending(next_state, pending, skip_reason, resume_block_callback):
    pending = _normalize_ai_pending(pending)
    if not pending:
        next_state["ai_pending"] = []
        return [], False
    if skip_reason:
        log.info("ИИ-очередь: %d вакансий отложено — %s", len(pending), skip_reason)
        next_state["ai_pending"] = pending
        return pending, False
    if not hh_ai.enabled():
        next_state["ai_pending"] = pending
        return pending, False
    groups, order = {}, []
    for item in pending:
        if item["part"] not in groups:
            groups[item["part"]] = []
            order.append(item["part"])
        groups[item["part"]].append(item)
    remaining = []
    changed = False
    for part_name in order:
        items = groups[part_name]
        path = SUMMARY_DIR / Path(part_name).name
        part_data = read_json(path, None)
        if not isinstance(part_data, dict):
            log.warning("ИИ-очередь: порция %s не найдена/повреждена — убираю %d записей",
                        part_name, len(items))
            changed = True
            continue
        vacs = _part_vacancies(part_data)
        vac_by_id = {str(v.get("id")): v for v in vacs}
        ids, analyzed_ids, unprocessed_ids = _ai_part_progress(part_data)
        unprocessed_set = set(unprocessed_ids)
        to_process = []
        for item in items:
            vid = item["vacancy_id"]
            if vid not in vac_by_id:
                log.warning("ИИ-очередь: вакансия %s отсутствует в порции %s — убираю",
                            vid, part_name)
                changed = True
                continue
            if vid not in unprocessed_set:
                changed = True
                continue
            if vid not in to_process:
                to_process.append(vid)
        if not to_process:
            continue
        new_ai = hh_ai.analyze_report_part(
            [vac_by_id[vid] for vid in to_process],
            resume_skip_reason=skip_reason,
            resume_block_callback=resume_block_callback)
        new_processed = _analysis_processed_ids(new_ai, to_process)
        merged_analyzed = list(analyzed_ids)
        for vid in new_processed:
            if vid not in merged_analyzed:
                merged_analyzed.append(vid)
        analyzed_set = set(merged_analyzed)
        remaining_ids = [vid for vid in ids if vid not in analyzed_set]
        old_ai = part_data.get("ai") if isinstance(part_data.get("ai"), dict) else {}
        rec_by_id = {}
        for rec in list(old_ai.get("recommendations") or []) + list(
                new_ai.get("recommendations") or []):
            if isinstance(rec, dict):
                rvid = str(rec.get("vacancy_id") or "")
                if rvid:
                    rec_by_id[rvid] = rec
        recs = [rec_by_id[vid] for vid in ids if vid in rec_by_id]
        old_diags = [str(x) for x in old_ai.get("diagnostics") or [] if str(x)]
        new_diags = [str(x) for x in new_ai.get("diagnostics") or [] if str(x)]
        diags = old_diags + [x for x in new_diags if x not in old_diags]
        old_notes = [str(x) for x in old_ai.get("notes") or [] if str(x)]
        new_notes = [str(x) for x in new_ai.get("notes") or [] if str(x)]
        notes = old_notes + [x for x in new_notes if x not in old_notes]
        if remaining_ids:
            new_errors = [str(x) for x in new_ai.get("errors") or [] if str(x)]
            if new_ai.get("status") in ("skipped", "error"):
                errors = [str(new_ai.get("reason") or "ИИ-анализ пропущен")]
            elif new_errors:
                errors = new_errors
            else:
                errors = [str(x) for x in old_ai.get("errors") or [] if str(x)]
        else:
            errors = []
            diags = [d for d in diags
                     if "не удалось разобрать JSON" not in d
                     and "max_tokens" not in d
                     and "дробление пакета" not in d]
        status = "analyzed" if merged_analyzed else (
            new_ai.get("status")
            if new_ai.get("status") in ("skipped", "error") else "analyzed")
        merged_ai = dict(old_ai)
        merged_ai.update({
            "enabled": True,
            "provider": old_ai.get("provider") or new_ai.get("provider"),
            "model": old_ai.get("model") or new_ai.get("model"),
            "status": status,
            "reason": None if not remaining_ids else (
                new_ai.get("reason")
                if new_ai.get("status") in ("skipped", "error")
                else old_ai.get("reason")),
            "total": len(ids),
            "analyzed": len(merged_analyzed),
            "analyzed_ids": merged_analyzed,
            "unprocessed_ids": remaining_ids,
            "recommendations": recs,
            "notes": notes,
            "diagnostics": diags,
            "errors": errors,
        })
        part_data["ai"] = merged_ai
        try:
            write_json_atomic(path, part_data)
            changed = True
        except OSError as exc:
            log.error("ИИ-очередь: не удалось сохранить порцию %s: %s", part_name, exc)
            remaining.extend(items)
            continue
        log.info("ИИ-очередь: порция %s — обработано %d, проанализировано %d из %d",
                 part_name, len(new_processed), len(merged_analyzed), len(ids))
        item_by_vid = {}
        for item in items:
            item_by_vid.setdefault(item["vacancy_id"], item)
        for vid in remaining_ids:
            base = item_by_vid.get(vid) or {
                "part": part_name, "vacancy_id": vid, "attempts": 0,
                "last_error": "", "added_at": "",
            }
            kept = dict(base)
            kept["attempts"] = int(base.get("attempts") or 0) + 1
            kept["last_error"] = (errors[-1] if errors else "")[:500]
            remaining.append(kept)
    remaining = _normalize_ai_pending(remaining)
    next_state["ai_pending"] = remaining
    return remaining, changed


def _queue_ai_pending(pending, part_file, ai_part):
    pending = _normalize_ai_pending(pending)
    if not isinstance(ai_part, dict) or not ai_part.get("enabled"):
        return pending
    known = {(item["part"], item["vacancy_id"]) for item in pending}
    errors = [str(x) for x in ai_part.get("errors") or [] if str(x)]
    last_error = errors[-1][:500] if errors else ""
    for raw_vid in ai_part.get("unprocessed_ids") or []:
        vid = str(raw_vid)
        if not vid.isdigit() or (part_file, vid) in known:
            continue
        known.add((part_file, vid))
        pending.append({"part": part_file, "vacancy_id": vid, "attempts": 0,
                        "last_error": last_error, "added_at": ""})
    return pending


def merge_summary_parts(parts):
    new_search, new_recs, seen_vids = [], [], set()
    status_changes, seen_events = [], set()
    messages, seen_messages = [], set()
    ai_parts = []
    for part in parts or []:
        if not isinstance(part, dict):
            continue
        for key, target in (("new_search", new_search), ("new_recs", new_recs)):
            for vacancy in part.get(key) or []:
                vid = _vacancy_id(vacancy)
                if vid and vid in seen_vids:
                    continue
                if vid:
                    seen_vids.add(vid)
                target.append(vacancy)
        for event in part.get("status_changes") or []:
            if not isinstance(event, dict):
                continue
            key = (str(event.get("vid") or ""), str(event.get("time") or ""),
                   str(event.get("status") or ""), str(event.get("code") or ""))
            if key in seen_events:
                continue
            seen_events.add(key)
            status_changes.append(event)
        for message in part.get("new_messages") or []:
            if not isinstance(message, dict):
                continue
            mid = message.get("id")
            if mid is not None:
                key = (str(message.get("vid") or ""), "id", str(mid))
            else:
                key = (str(message.get("vid") or ""), str(message.get("time") or ""),
                       str(message.get("author") or ""), str(message.get("text") or ""))
            if key in seen_messages:
                continue
            seen_messages.add(key)
            messages.append(message)
        if isinstance(part.get("ai"), dict):
            ai_parts.append(part["ai"])
    status_changes.sort(key=lambda e: str(e.get("time") or ""))
    return {
        "new_search": new_search, "new_recs": new_recs,
        "status_changes": status_changes, "new_messages": messages,
        "ai": ai_parts,
    }


def build_unified_report(state, parts, started, trigger, partial, errors,
                         session_error, block_error, status_rows, chat_ok,
                         negotiations_ok, result, content, max_bytes,
                         applied_ids=None):
    merged = merge_summary_parts(parts)
    nsearch = len(merged["new_search"])
    nrec = len(merged["new_recs"])
    total_vac = nsearch + nrec
    total_sc = len(merged["status_changes"])
    total_msg = len(merged["new_messages"])
    fresh_search = len(result.get("new_search") or [])
    fresh_recs = len(result.get("new_recs") or [])
    fresh_changes = len(result.get("status_changes") or [])
    fresh_messages = len(result.get("new_messages") or [])
    if content:
        bits = []
        if fresh_search + fresh_recs:
            bits.append(f"вакансий +{fresh_search + fresh_recs} "
                        f"(поиск {fresh_search}, рек {fresh_recs})")
        if fresh_changes:
            bits.append(f"изменений статусов {fresh_changes}")
        if fresh_messages:
            bits.append(f"сообщений {fresh_messages}")
        fresh_line = ", ".join(bits) if bits else "новых данных нет"
    else:
        fresh_line = "новых данных нет"
    header_lines = [
        (f"- Сформировано: {started:%Y-%m-%d %H:%M:%S} (МСК), "
         + ("ручной запуск (/hh)" if trigger == "manual" else "плановый")),
        f"- Окно с: {state.get('opened_at') or '—'}; прогонов в сводке: {len(parts)}",
        (f"- Накоплено: вакансий {total_vac} (поиск: {nsearch}, рекомендации HH: {nrec}); "
         f"изменений статусов: {total_sc}; сообщений: {total_msg}"),
        f"- Текущий прогон: {fresh_line}",
    ]
    dropped = state.get("dropped") or {}
    if dropped.get("runs"):
        header_lines.append(
            f"- ⚠️ Сработал лимит {hh_summary.format_limit(max_bytes)}: из сводки убраны "
            f"самые старые прогоны ({dropped['runs']} шт., до {dropped.get('until') or '—'}). "
            "Полные отчёты и порции сохранены в data/reports/ и data/summary_parts/.")
    if partial:
        header_lines.append("- ⚠️ Текущий прогон частичный — см. раздел "
                            "«Ошибки и предупреждения» ниже.")
    merged_result = {
        "new_search": merged["new_search"], "new_recs": merged["new_recs"],
        "status_changes": merged["status_changes"], "new_messages": merged["new_messages"],
        "errors": [],
    }
    text = build_report(
        merged_result, started, trigger, partial, errors, session_error,
        block_error, status_rows, merged["status_changes"],
        merged["new_messages"], chat_ok, len(status_rows or []), negotiations_ok,
        report_title="HH Scout — накопленная сводка",
        header_lines=header_lines,
        changes_heading="Изменения статусов за период")
    applied = {str(x) for x in (applied_ids or []) if str(x)}
    for row in status_rows or []:
        if isinstance(row, dict) and row.get("vid"):
            applied.add(str(row["vid"]))
    ai_section = hh_ai.render_cached_section(
        merged["ai"], merged["new_search"] + merged["new_recs"],
        applied_ids=applied)
    if ai_section:
        text = text.rstrip() + "\n\n" + ai_section.rstrip() + "\n"
    return text


def make_summary_caption(result, started, partial, trigger, nparts,
                         reminder=False, dropped_runs=0):
    nsearch = len(result.get("new_search") or [])
    nrec = len(result.get("new_recs") or [])
    parts = [f"HH Scout — сводка {started:%Y-%m-%d %H:%M}"]
    if reminder:
        parts.append("новых данных нет")
    else:
        parts.append(f"вакансий +{nsearch + nrec} (поиск {nsearch}, рек {nrec})")
        if result.get("status_changes"):
            parts.append(f"изменений статусов {len(result['status_changes'])}")
        if result.get("new_messages"):
            parts.append(f"сообщений {len(result['new_messages'])}")
    parts.append(f"в сводке прогонов {nparts}")
    if trigger == "manual":
        parts.append("закрываю окно (/hh)")
    elif reminder:
        parts.append("напиши /hh, чтобы закрыть сводку")
    if dropped_runs:
        parts.append(f"⚠️ убрано старых прогонов по лимиту: {dropped_runs}")
    if partial:
        parts.append("⚠️ частичный прогон")
    return ", ".join(parts)[:1024]


def make_caption(result, started, partial):
    nsearch = len(result["new_search"])
    nrec = len(result["new_recs"])
    parts = [f"HH Daily {started:%Y-%m-%d %H:%M}",
             f"вакансий +{nsearch + nrec} (поиск {nsearch}, рек {nrec})"]
    if result.get("status_changes"):
        parts.append(f"изменений статусов {len(result['status_changes'])}")
    if result.get("new_messages"):
        parts.append(f"сообщений {len(result['new_messages'])}")
    if partial:
        parts.append("⚠️ частичный прогон")
    return ", ".join(parts)[:1024]


def make_reminder_caption(digest, started):
    parts = [f"HH Scout: напоминание {started:%Y-%m-%d %H:%M}",
             "новых данных нет"]
    if digest:
        parts.append(f"прогонов в сводке {digest['totals']['chunks']}")
    parts.append("напиши /hh, чтобы закрыть сводку")
    return ", ".join(parts)[:1024]


def make_digest_caption(result, started, partial, trigger, digest,
                        reminder=False):
    nsearch = len(result.get("new_search") or [])
    nrec = len(result.get("new_recs") or [])
    parts = [f"HH Scout — сводка {started:%Y-%m-%d %H:%M}"]
    if reminder:
        parts.append("новых данных нет")
    else:
        parts.append(f"вакансий +{nsearch + nrec} (поиск {nsearch}, рек {nrec})")
        if result.get("status_changes"):
            parts.append(f"изменений статусов {len(result['status_changes'])}")
        if result.get("new_messages"):
            parts.append(f"сообщений {len(result['new_messages'])}")
    totals = digest["totals"]
    parts.append(
        f"в сводке прогонов {totals['chunks']}, "
        f"вакансий {totals['new_search'] + totals['new_recs']}")
    if trigger == "manual":
        parts.append("закрываю окно (/hh)")
    elif reminder:
        parts.append("напиши /hh, чтобы закрыть сводку")
    dropped_runs = int(((digest.get("summary") or {}).get("dropped") or {}).get("runs") or 0)
    if dropped_runs:
        parts.append(f"⚠️ убрано старых прогонов по лимиту: {dropped_runs}")
    if partial:
        parts.append("⚠️ частичный прогон")
    return ", ".join(parts)[:1024]


def unique_report_path(started):
    base = started.strftime("hh_daily_%Y-%m-%d_%H%M")
    path = REPORTS_DIR / f"{base}.md"
    n = 2
    while path.exists():
        path = REPORTS_DIR / f"{base}_{n}.md"
        n += 1
    return path


# --------------------------------------------------------------------------- #
# Основной прогон
# --------------------------------------------------------------------------- #
def run_locked(trigger="scheduled", dry_run=False):
    started = now_local()
    started_naive = started.replace(tzinfo=None)
    started_str = started.strftime("%Y-%m-%d %H:%M:%S")
    log.info("=== HH daily: start trigger=%s dry_run=%s ===", trigger, dry_run)
    if not dry_run:
        if not recover_pending():
            log.error("pending-журнал не восстановлен — прерываю прогон")
            return 1
        cleanup_orphan_temps()
    state = load_daily_state()
    state["summary"] = hh_summary.normalize_summary(state.get("summary"))
    if not isinstance(state.get("archived_vacancies"), dict):
        state["archived_vacancies"] = {}
    seen = load_seen()
    history = load_history()

    blocked_until = _parse_local(state.get("blocked_until"))
    if blocked_until and blocked_until > started_naive:
        log.info("HH на паузе до %s — пропускаю запросы", state.get("blocked_until"))
        if trigger == "manual" and not dry_run:
            deliver_batch([text_payload(
                f"⛔ HH Scout: доступ к hh.ru на паузе до {state.get('blocked_until')} "
                "после ограничения запросов.")])
        return 0

    result = {
        "new_search": [], "new_recs": [], "status_changes": [], "new_messages": [],
        "errors": [],
    }
    session_error = None
    block_error = None
    negotiations_ok = False
    status_rows = None
    chat_ok = {}
    next_history = history
    applied = history_applied_ids(history)
    search_ids = set()
    rec_ids = set()
    next_markers = {}
    next_archived = None

    cookie = None
    try:
        cookie = hs.session_cookie()
    except hs.ScoutError as exc:
        session_error = str(exc)
        log.warning("сессия HH: %s", exc)

    site = RobustSite()

    # 1. Отклики и переписка
    if cookie:
        neg = collect_negotiations(site, cookie, state, started_naive)
        result["errors"].extend(neg["errors"])
        if neg.get("block_error") is not None:
            block_error = neg["block_error"]
            result["errors"].append(f"Блокировка HH: {block_error}")
        if neg.get("session_error"):
            session_error = session_error or neg["session_error"]
        if neg["ok"]:
            negotiations_ok = True
            applied |= neg["applied"]
            status_rows = neg["status_rows"]
            result["status_changes"] = neg["status_changes"]
            result["new_messages"] = neg["new_messages"]
            next_markers = neg["new_chat_markers"]
            chat_ok = neg["chat_ok"]
            if isinstance(neg.get("archived_vacancies"), dict):
                next_archived = neg["archived_vacancies"]
            if neg["next_history"] is not None:
                next_history = neg["next_history"]
    # 2. Обычный поиск (публичный сайт)
    if block_error is None:
        search_res = collect_search(site, seen, applied, SEARCH_LIMIT)
        result["errors"].extend(search_res["errors"])
        result["new_search"] = search_res["vacancies"]
        search_ids = search_res["ids"]
        if search_res.get("block_error") is not None:
            block_error = search_res["block_error"]
            result["errors"].append(f"Блокировка HH: {block_error}")
        if search_res.get("session_error"):
            session_error = session_error or search_res["session_error"]
    # 3. Персональные рекомендации (живой запрос, без жёстких фильтров)
    if block_error is None and cookie and not session_error:
        resume_id = load_config().get("resume_id")
        if not resume_id:
            result["errors"].append("Не найден resume_id в config.json — рекомендации пропущены.")
        else:
            rec_res = collect_recommendations(
                site, cookie, str(resume_id), seen, applied, search_ids, REC_LIMIT)
            result["errors"].extend(rec_res["errors"])
            result["new_recs"] = rec_res["vacancies"]
            rec_ids = rec_res["ids"]
            if rec_res.get("block_error") is not None:
                block_error = rec_res["block_error"]
                result["errors"].append(f"Блокировка HH: {block_error}")
            if rec_res.get("session_error"):
                session_error = session_error or rec_res["session_error"]

    if session_error and not any(session_error in e for e in result["errors"]):
        result["errors"].append(f"Сессия HH: {session_error}")
    if block_error is not None and not any(str(block_error) in e for e in result["errors"]):
        result["errors"].append(f"Блокировка HH: {block_error}")

    partial = bool(result["errors"] or session_error or block_error)
    # --- ИИ не должен обращаться к HH за резюме после ограничения/истечения сессии ---
    ai_skip_reason = None
    if block_error is not None:
        ai_skip_reason = (f"доступ к hh.ru ограничен ({block_error}); "
                          "запрос резюме не выполнялся")
    elif session_error:
        ai_skip_reason = (f"сессия HH недействительна или отсутствует ({session_error}); "
                          "запрос резюме не выполнялся")
    elif not cookie:
        ai_skip_reason = "нет cookie сессии HH; запрос резюме не выполнялся"
    # --- новое состояние ---
    next_state = copy.deepcopy(state)
    next_state["ai_pending"] = _normalize_ai_pending(state.get("ai_pending"))
    if next_archived is not None:
        next_state["archived_vacancies"] = next_archived
    alerts = []
    now_full = now_local().strftime("%Y-%m-%d %H:%M:%S")
    if block_error is not None:
        prev_count = int(state.get("block_count") or 0)
        hours = min(BLOCK_MAX_HOURS, BLOCK_BASE_HOURS * (2 ** min(prev_count, 10)))
        until = now_local() + timedelta(hours=hours)
        retry_after = getattr(block_error, "retry_after", None)
        if retry_after is not None:
            try:
                until = max(until, now_local() + timedelta(seconds=float(retry_after)))
            except (TypeError, ValueError):
                pass
        next_state["blocked_until"] = until.strftime("%Y-%m-%d %H:%M:%S")
        next_state["block_count"] = prev_count + 1
        if not state.get("block_alerted"):
            alerts.append(text_payload(
                f"⛔ HH Scout: hh.ru ограничил доступ ({block_error}). "
                f"Запросы остановлены, следующая попытка не раньше "
                f"{next_state['blocked_until']}."))
            next_state["block_alerted"] = True
    else:
        next_state["blocked_until"] = None
        next_state["block_count"] = 0
        next_state["block_alerted"] = False

    cookie_hash = (hashlib.sha256(cookie.encode("utf-8")).hexdigest()
                   if cookie else "missing")
    if session_error:
        if state.get("session_alert_hash") != cookie_hash:
            alerts.append(text_payload(
                "🔑 HH Scout: сессия HH недействительна или отсутствует — "
                "обновите session_cookie.txt в каталоге данных. Обычный поиск работает, "
                "рекомендации и отклики недоступны."))
            next_state["session_alert_hash"] = cookie_hash
    elif cookie and not block_error and negotiations_ok:
        next_state["session_alert_hash"] = None

    new_ids = {str(v["id"]) for v in result["new_search"]} | {
        str(v["id"]) for v in result["new_recs"]}
    next_seen = seen | new_ids
    markers = dict(state.get("last_seen_message_ids") or {})
    for cid, marker in (next_markers or {}).items():
        try:
            markers[str(cid)] = int(marker)
        except (TypeError, ValueError):
            pass
    next_state["last_seen_message_ids"] = markers
    if negotiations_ok:
        next_state["last_status_sync_at"] = now_full
    if not partial:
        next_state["last_success_at"] = now_full

    def _register_ai_hh_block(exc):
        """Ограничение HH обнаружено при запросе резюме — включить тот же cooldown."""
        prev_count = int(state.get("block_count") or 0)
        hours = min(BLOCK_MAX_HOURS, BLOCK_BASE_HOURS * (2 ** min(prev_count, 10)))
        until = now_local() + timedelta(hours=hours)
        retry_after = getattr(exc, "retry_after", None)
        if retry_after is not None:
            try:
                until = max(until, now_local() + timedelta(seconds=float(retry_after)))
            except (TypeError, ValueError):
                pass
        next_state["blocked_until"] = until.strftime("%Y-%m-%d %H:%M:%S")
        next_state["block_count"] = prev_count + 1
        if not state.get("block_alerted") and not next_state.get("block_alerted"):
            alerts.append(text_payload(
                f"⛔ HH Scout: hh.ru ограничил доступ ({exc}). "
                f"Запросы остановлены, следующая попытка не раньше "
                f"{next_state['blocked_until']}."))
            next_state["block_alerted"] = True

    if not dry_run:
        ai_pending_work = _discover_ai_pending(next_state)
        if ai_pending_work:
            ai_pending_work, _recovered = _recover_ai_pending(
                next_state, ai_pending_work, ai_skip_reason, _register_ai_hh_block)
            next_state["ai_pending"] = ai_pending_work

    # --- отчёт ---
    content = bool(result["new_search"] or result["new_recs"]
                   or result["status_changes"] or result["new_messages"])
    report_path = None
    report_text = None
    ai_part = None
    fresh_vacancies = list(result["new_search"]) + list(result["new_recs"])
    if content:
        ai_part = attach_ai_data(fresh_vacancies, ai_skip_reason,
                                 _register_ai_hh_block)
        report_text = build_report(
            result, started, trigger, partial, result["errors"], session_error,
            block_error, status_rows, result["status_changes"],
            result["new_messages"], chat_ok, len(status_rows or []), negotiations_ok)
        ai_section = hh_ai.render_ai_part(ai_part, fresh_vacancies)
        if ai_section:
            report_text = report_text.rstrip() + "\n\n" + ai_section.rstrip() + "\n"
        if dry_run:
            report_path = unique_report_path(started)
            try:
                write_text_atomic(report_path, report_text)
            except OSError as exc:
                log.error("dry-run: не удалось записать отчёт: %s", exc)
                return 1
            log.info("dry-run отчёт: %s", report_path)
            return 0
        report_path = unique_report_path(started)
        try:
            write_text_atomic(report_path, report_text)
        except OSError as exc:
            log.error("не удалось записать отчёт %s: %s", report_path, exc)
            return 1
    elif dry_run:
        # в dry-run всё равно сохраняем текстовый отчёт для проверки
        report_text = build_report(
            result, started, trigger, partial, result["errors"], session_error,
            block_error, status_rows, result["status_changes"],
            result["new_messages"], chat_ok, len(status_rows or []), negotiations_ok)
        empty_ai = attach_ai_data([], ai_skip_reason, _register_ai_hh_block)
        ai_section = hh_ai.render_ai_part(empty_ai, [])
        if ai_section:
            report_text = report_text.rstrip() + "\n\n" + ai_section.rstrip() + "\n"
        report_path = unique_report_path(started)
        write_text_atomic(report_path, report_text)
        log.info("dry-run отчёт (без изменений): %s", report_path)
        return 0

    if dry_run:
        return 0

    # --- накопительная сводка до /hh ---
    summary_work = hh_summary.normalize_summary(next_state.get("summary"))
    if content and report_path is not None:
        part_payload = {
            "at": started.strftime("%Y-%m-%d %H:%M"),
            "trigger": trigger,
            "new_search": result["new_search"],
            "new_recs": result["new_recs"],
            "status_changes": result["status_changes"],
            "new_messages": result["new_messages"],
            "ai": ai_part or {"enabled": False},
        }
        try:
            part_path = hh_summary.write_part(SUMMARY_DIR, started, part_payload)
        except OSError as exc:
            log.error("не удалось сохранить порцию сводки: %s", exc)
            return 1
        summary_work = hh_summary.add_part(
            summary_work, part_path, at=started.strftime("%Y-%m-%d %H:%M"),
            trigger=trigger)
        if isinstance(ai_part, dict) and ai_part.get("unprocessed_ids"):
            next_state["ai_pending"] = _queue_ai_pending(
                next_state.get("ai_pending"), part_path.name, ai_part)
    window = None
    if summary_work.get("parts"):
        def _render_unified(state, parts):
            return build_unified_report(
                state, parts, started, trigger, partial, result["errors"],
                session_error, block_error, status_rows, chat_ok, negotiations_ok,
                result, content, SUMMARY_MAX_BYTES, applied)

        window = hh_summary.render_window(
            summary_work, SUMMARY_DIR, max_bytes=SUMMARY_MAX_BYTES,
            render_fn=_render_unified,
            now_text=started.strftime("%Y-%m-%d %H:%M"))
        summary_work = window["summary"]

    deliveries = list(alerts)
    sent_summary = False
    if window is not None and window.get("text") and summary_work.get("parts"):
        reminder = not content
        caption = make_summary_caption(
            result, started, partial, trigger, len(summary_work["parts"]),
            reminder=reminder, dropped_runs=window.get("dropped_total", 0))
        digest_name = f"hh_summary_{started:%Y-%m-%d_%H%M}.md"
        deliveries.append(document_payload(digest_name, window["text"], caption))
        sent_summary = True
    elif trigger == "manual":
        note = (f"HH Scout: запуск выполнен ({started:%Y-%m-%d %H:%M}) — "
                "новых вакансий и изменений нет.")
        if result["errors"]:
            note += " Ошибки: " + "; ".join(result["errors"][:3])
        deliveries.append(text_payload(note))

    if trigger == "manual" and sent_summary:
        # /hh закрывает окно после успешной доставки: снимок состояния очищает накопитель
        next_state["summary"] = hh_summary.empty_summary()
    else:
        next_state["summary"] = summary_work
    if sent_summary:
        log.info("сводка: прогонов %d, выброшено по лимиту %d, размер %d байт",
                 len(summary_work["parts"]), window.get("dropped_total", 0),
                 len(window["text"].encode("utf-8")))

    snapshot = make_snapshot(next_state, next_seen, next_history)
    if deliveries:
        ok = deliver_batch(deliveries, snapshot)
        if not ok:
            log.error("не удалось доставить отчёт/уведомления в mailbox")
            return 1
        log.info("доставлено в mailbox: %d сообщений", len(deliveries))
    else:
        try:
            apply_state_snapshot(snapshot)
        except OSError as exc:
            log.error("не удалось сохранить состояние: %s", exc)
            return 1
    if report_path is not None:
        log.info("отчёт: %s", report_path)
    log.info("=== HH daily: done partial=%s new_search=%d new_recs=%d "
             "status_changes=%d new_messages=%d ===",
             partial, len(result["new_search"]), len(result["new_recs"]),
             len(result["status_changes"]), len(result["new_messages"]))
    return 0


# --------------------------------------------------------------------------- #
# Планировщик и ручные запросы (/hh из Telegram)
# --------------------------------------------------------------------------- #
def parse_schedule(raw=SCHEDULE_RAW):
    slots = []
    for part in str(raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        match = re.match(r"^(\d{1,2}):(\d{2})$", part)
        if not match:
            raise ValueError(f"Некорректный слот расписания: {part!r}")
        hour, minute = int(match.group(1)), int(match.group(2))
        if not (0 <= hour < 24 and 0 <= minute < 60):
            raise ValueError(f"Некорректный слот расписания: {part!r}")
        slots.append((hour, minute))
    if not slots:
        raise ValueError("HH_SCHEDULE пуст")
    return sorted(set(slots))


def next_slot_local(now, slots):
    naive = now.replace(tzinfo=None)
    for day in (0, 1):
        date = naive.date() + timedelta(days=day)
        for hour, minute in slots:
            candidate = datetime(date.year, date.month, date.day, hour, minute)
            if candidate > naive:
                return candidate.replace(tzinfo=now.tzinfo)
    raise RuntimeError("не удалось вычислить следующий слот")


def recover_under_lock():
    with run_lock() as acquired:
        if not acquired:
            log.info("lock занят — восстановление pending отложено")
            return
        recover_pending()
        cleanup_orphan_temps()


def handle_manual_request(path):
    with run_lock() as acquired:
        if not acquired:
            log.info("lock занят — ручной запрос %s подождёт", path.name)
            return False
        processing = path.with_name(path.stem + ".processing")
        try:
            path.rename(processing)
        except OSError:
            return True  # уже забрали
        try:
            request = read_json(processing, {})
            if not isinstance(request, dict):
                request = {}
            log.info("[manual] запрос %s (chat_id=%s)", path.name, request.get("chat_id"))
            try:
                run_locked(trigger="manual", dry_run=False)
            except Exception as exc:  # noqa: BLE001
                log.exception("[manual] прогон упал: %s", exc)
                try:
                    deliver_batch([text_payload(
                        f"⚠️ HH Scout: ручной прогон завершился ошибкой: {str(exc)[:300]}")])
                except Exception:
                    log.exception("[manual] не удалось отправить уведомление об ошибке")
        finally:
            try:
                processing.unlink()
            except OSError:
                pass
    return True


def handle_scheduled():
    with run_lock() as acquired:
        if not acquired:
            log.info("lock занят — плановый прогон пропущен (идёт другой запуск)")
            return False
        run_locked(trigger="scheduled", dry_run=False)
    return True


def scheduler_loop():
    slots = parse_schedule()
    log.info("HH daily scheduler: slots=%s, to_hh=%s, to_bot=%s, chat_id=%s",
             ", ".join(f"{h:02d}:{m:02d}" for h, m in slots), TO_HH, TO_BOT, CHAT_ID)
    recover_under_lock()
    next_slot = next_slot_local(now_local(), slots)
    log.info("следующий плановый запуск: %s", next_slot.strftime("%Y-%m-%d %H:%M"))
    while True:
        try:
            requests = pending_requests()
            if requests:
                handled = handle_manual_request(requests[0])
                if handled:
                    # после ручного запуска пересчитываем плановый слот, если он прошёл
                    if now_local() >= next_slot:
                        handle_scheduled()
                        next_slot = next_slot_local(now_local() + timedelta(seconds=1), slots)
                        log.info("следующий плановый запуск: %s",
                                 next_slot.strftime("%Y-%m-%d %H:%M"))
                    continue
                time.sleep(2)
                continue
            now = now_local()
            if now >= next_slot:
                handle_scheduled()
                next_slot = next_slot_local(now_local() + timedelta(seconds=1), slots)
                log.info("следующий плановый запуск: %s",
                         next_slot.strftime("%Y-%m-%d %H:%M"))
                continue
            remain = (next_slot - now).total_seconds()
            time.sleep(max(1.0, min(10.0, remain)))
        except KeyboardInterrupt:
            log.info("scheduler: остановлен пользователем")
            return
        except Exception:
            log.exception("scheduler: ошибка цикла; продолжаю через 10 c")
            time.sleep(10)


def main(argv=None):
    parser = argparse.ArgumentParser(description="HH daily pipeline / scheduler")
    parser.add_argument("--once", action="store_true", help="Один немедленный прогон")
    parser.add_argument("--no-send", action="store_true",
                        help="С --once: отчёт только локально, без mailbox и без изменения состояния")
    parser.add_argument("--loop", action="store_true", help="Цикл по расписанию + ручные запросы")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=os.environ.get("HH_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s :: %(message)s",
        stream=sys.stdout, force=True,
    )
    if args.no_send and not args.once:
        parser.error("--no-send используется только с --once")
    if args.once:
        with run_lock() as acquired:
            if not acquired:
                log.error("другой запуск уже выполняется (lock занят)")
                return 1
            return run_locked(trigger="manual", dry_run=args.no_send)
    return scheduler_loop() or 0


if __name__ == "__main__":
    sys.exit(main())
