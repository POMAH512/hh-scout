#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Файловый mailbox: доставка сообщений и восстановление pending-журнала.

Формат каталогов:
  <to_bot>/msg-*.json  — исходящие сообщения для внешнего потребителя (бот);
  <to_hh>/req-*.json   — входящие ручные запросы;
  <pending_path>       — журнал незавершённой доставки со снимком состояния.

Доставка идемпотентна: сначала пишутся `.tmp-*` и pending-журнал, затем
переименование в `msg-*.json`, затем применение состояния и удаление журнала.
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from pathlib import Path

import hh_storage as storage
from hh_config import now_local

log = logging.getLogger("hh_mailbox")


class Mailbox:
    """Атомарная доставка сообщений через файловый mailbox."""

    def __init__(self, to_bot, to_hh, pending_path, chat_id=0):
        self.to_bot = Path(to_bot)
        self.to_hh = Path(to_hh)
        self.pending_path = Path(pending_path)
        self.chat_id = int(chat_id or 0)

    def text_payload(self, text):
        return {
            "chat_id": self.chat_id,
            "type": "text",
            "text": text,
            "created_at": now_local().isoformat(timespec="seconds"),
        }

    def document_payload(self, filename, text, caption=""):
        return {
            "chat_id": self.chat_id,
            "type": "document",
            "filename": filename,
            "text": text,
            "caption": caption,
            "created_at": now_local().isoformat(timespec="seconds"),
        }

    def pending_requests(self):
        if not self.to_hh.exists():
            return []
        return sorted(self.to_hh.glob("req-*.json"))

    def cleanup_orphan_temps(self):
        if self.pending_path.exists():
            return
        if self.to_bot.exists():
            for path in self.to_bot.glob(".tmp-*"):
                try:
                    path.unlink()
                except OSError:
                    pass

    def recover_pending(self, apply_snapshot=None):
        if not self.pending_path.exists():
            return True
        journal = storage.read_json(self.pending_path, None)
        if not isinstance(journal, dict):
            log.error("pending-журнал повреждён — переименовываю в .bad")
            try:
                self.pending_path.replace(self.pending_path.with_suffix(".bad"))
            except OSError:
                pass
            return True
        items = journal.get("items") or []
        try:
            self.to_bot.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            log.error("pending: нет доступа к %s: %s", self.to_bot, exc)
            return False
        for item in items:
            tmp = self.to_bot / str(item.get("tmp") or "")
            final = self.to_bot / str(item.get("final") or "")
            if not item.get("final"):
                continue
            try:
                if tmp.exists() and tmp.name:
                    os.replace(str(tmp), str(final))
            except OSError as exc:
                log.error("pending: не удалось завершить доставку %s: %s", tmp, exc)
                return False
        snapshot = journal.get("state")
        if isinstance(snapshot, dict) and apply_snapshot is not None:
            try:
                apply_snapshot(snapshot)
            except OSError as exc:
                log.error("pending: не удалось применить состояние: %s", exc)
                return False
        try:
            self.pending_path.unlink()
        except OSError as exc:
            log.warning("pending: не удалось удалить журнал: %s", exc)
        log.info("pending: восстановление завершено (%d доставок)", len(items))
        return True

    def deliver_batch(self, payloads, state_snapshot=None, apply_snapshot=None):
        """Атомарно доставить сообщения в to_bot; состояние применить после записи."""
        if not payloads:
            if state_snapshot is not None and apply_snapshot is not None:
                apply_snapshot(state_snapshot)
            return True
        try:
            self.to_bot.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            log.error("mailbox: не удалось создать %s: %s", self.to_bot, exc)
            return False
        run_id = f"{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}"
        items = []
        for idx, payload in enumerate(payloads):
            tmp_name = f".tmp-{run_id}-{idx}.json"
            final_name = f"msg-{run_id}-{idx}.json"
            try:
                storage.write_text_atomic(
                    self.to_bot / tmp_name,
                    json.dumps(payload, ensure_ascii=False))
            except OSError as exc:
                log.error("mailbox: не удалось записать временный файл: %s", exc)
                return False
            items.append({"tmp": tmp_name, "final": final_name})
        journal = {"created_at": now_local().strftime("%Y-%m-%d %H:%M:%S"),
                   "items": items, "state": state_snapshot}
        try:
            storage.write_json_atomic(self.pending_path, journal)
        except OSError as exc:
            log.error("mailbox: не удалось записать pending-журнал: %s", exc)
            return False
        for item in items:
            tmp = self.to_bot / item["tmp"]
            final = self.to_bot / item["final"]
            try:
                if tmp.exists():
                    os.replace(str(tmp), str(final))
            except OSError as exc:
                log.error("mailbox: не удалось переименовать %s: %s", tmp, exc)
                return False
        if state_snapshot is not None and apply_snapshot is not None:
            try:
                apply_snapshot(state_snapshot)
            except OSError as exc:
                log.error("состояние не сохранено после доставки: %s; pending оставлен", exc)
                return False
        try:
            self.pending_path.unlink()
        except OSError as exc:
            log.warning("не удалось удалить pending-журнал: %s", exc)
        return True
