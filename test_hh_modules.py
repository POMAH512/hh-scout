#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Офлайн-тесты выделенных модулей: hh_config, hh_storage, hh_mailbox."""
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

import hh_config
import hh_mailbox
import hh_storage


class ConfigTests(unittest.TestCase):
    def test_paths_from_env(self):
        env = {
            "HH_DATA_DIR": "data-test",
            "HH_MAILBOX_TO_BOT": "bot-dir",
            "HH_MAILBOX_TO_HH": "hh-dir",
        }
        paths = hh_config.Paths.from_env(env)
        self.assertEqual(paths.data_dir, Path("data-test"))
        self.assertEqual(paths.reports_dir, Path("data-test") / "reports")
        self.assertEqual(paths.daily_state, Path("data-test") / "daily_state.json")
        self.assertEqual(paths.seen, Path("data-test") / "seen.json")
        self.assertEqual(paths.usage, Path("data-test") / "ai_usage.json")
        self.assertEqual(paths.to_bot, Path("bot-dir"))
        self.assertEqual(paths.to_hh, Path("hh-dir"))

    def test_daily_config_defaults_and_overrides(self):
        cfg = hh_config.DailyConfig.from_env({})
        self.assertEqual(cfg.chat_id, 0)
        self.assertEqual(cfg.schedule_raw, "09:00,15:00,21:00")
        self.assertEqual(cfg.search_limit, 25)
        self.assertEqual(cfg.rec_limit, 50)
        self.assertEqual(cfg.retry_attempts, 4)
        self.assertEqual(cfg.retry_max, 60.0)
        cfg = hh_config.DailyConfig.from_env({
            "HH_CHAT_ID": "42", "HH_SCHEDULE": "10:00,18:00",
            "HH_SEARCH_LIMIT": "5", "HH_RECOMMEND_LIMIT": "7",
            "HH_RETRY_ATTEMPTS": "2", "HH_BLOCK_BASE_HOURS": "1.5",
            "HH_SUMMARY_MAX_MB": "12.5",
        })
        self.assertEqual(cfg.chat_id, 42)
        self.assertEqual(cfg.schedule_raw, "10:00,18:00")
        self.assertEqual(cfg.search_limit, 5)
        self.assertEqual(cfg.rec_limit, 7)
        self.assertEqual(cfg.retry_attempts, 2)
        self.assertEqual(cfg.block_base_hours, 1.5)
        self.assertEqual(cfg.summary_max_mb, 12.5)

    def test_daily_config_bad_value(self):
        with self.assertRaises(ValueError):
            hh_config.DailyConfig.from_env({"HH_SEARCH_LIMIT": "abc"})
        with self.assertRaises(ValueError):
            hh_config.DailyConfig.from_env({"HH_RETRY_MAX": "x"})

    def test_parse_local(self):
        self.assertEqual(hh_config.parse_local("2026-12-19 09:00:00"),
                         datetime(2026, 12, 19, 9, 0))
        self.assertEqual(hh_config.parse_local("2026-12-19 09:00"),
                         datetime(2026, 12, 19, 9, 0))
        self.assertIsNone(hh_config.parse_local(""))
        self.assertIsNone(hh_config.parse_local("не дата"))


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_write_read_json(self):
        path = self.root / "sub" / "x.json"
        hh_storage.write_json_atomic(path, {"a": 1, "т": "да"})
        self.assertEqual(hh_storage.read_json(path, None), {"a": 1, "т": "да"})
        self.assertEqual(hh_storage.read_json(self.root / "missing.json", "d"), "d")
        path.write_text("{broken", encoding="utf-8")
        self.assertEqual(hh_storage.read_json(path, "fallback", attempts=1), "fallback")

    def test_state_loaders(self):
        state = hh_storage.load_daily_state(self.root / "state.json")
        self.assertEqual(state["block_count"], 0)
        self.assertEqual(state["last_seen_message_ids"], {})
        self.assertIsNone(state["blocked_until"])

        seen_path = self.root / "seen.json"
        seen_path.write_text(json.dumps({"ids": ["1", "x", 2]}), encoding="utf-8")
        self.assertEqual(hh_storage.load_seen(seen_path), {"1", "2"})

        history_path = self.root / "history.json"
        history_path.write_text(json.dumps({"topics": {"a": {}}}), encoding="utf-8")
        self.assertEqual(hh_storage.load_history(history_path), {"topics": {"a": {}}})
        self.assertEqual(hh_storage.load_history(self.root / "none.json"), {"topics": {}})
        self.assertEqual(hh_storage.load_config(self.root / "config.json"), {})

    def test_snapshot_roundtrip(self):
        paths = hh_storage.StatePaths(
            self.root / "daily.json", self.root / "seen.json",
            self.root / "history.json", self.root / "config.json")
        snapshot = hh_storage.make_snapshot(
            {"block_count": 1}, {"10", "9"}, {"topics": {"a": {}}})
        self.assertEqual(snapshot["seen"], ["10", "9"])
        hh_storage.apply_state_snapshot(snapshot, paths)
        self.assertEqual(hh_storage.read_json(paths.daily_state, None),
                         {"block_count": 1})
        self.assertEqual(hh_storage.read_json(paths.seen, None), ["10", "9"])
        self.assertEqual(hh_storage.read_json(paths.history, None),
                         {"topics": {"a": {}}})

    def test_run_lock_writes_holder(self):
        lock = self.root / "data" / "run.lock"
        with hh_storage.run_lock(lock) as acquired:
            self.assertTrue(acquired)
        self.assertTrue(lock.exists())
        self.assertIn(" ", lock.read_text(encoding="utf-8"))


class MailboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.to_bot = self.root / "to_bot"
        self.to_hh = self.root / "to_hh"
        self.to_bot.mkdir()
        self.to_hh.mkdir()
        self.pending = self.root / "pending.json"
        self.box = hh_mailbox.Mailbox(self.to_bot, self.to_hh, self.pending,
                                      chat_id=77)

    def tearDown(self):
        self.tmp.cleanup()

    def test_payloads_and_pending_requests(self):
        text = self.box.text_payload("hi")
        self.assertEqual(text["chat_id"], 77)
        self.assertEqual(text["type"], "text")
        doc = self.box.document_payload("r.md", "body", "caption")
        self.assertEqual(doc["filename"], "r.md")
        self.assertEqual(doc["caption"], "caption")
        (self.to_hh / "req-2.json").write_text("{}", encoding="utf-8")
        (self.to_hh / "req-1.json").write_text("{}", encoding="utf-8")
        self.assertEqual([p.name for p in self.box.pending_requests()],
                         ["req-1.json", "req-2.json"])

    def test_deliver_batch_applies_snapshot(self):
        applied = []
        payload = self.box.text_payload("hello")
        self.assertTrue(self.box.deliver_batch([payload], {"seen": ["1"]},
                                               applied.append))
        self.assertEqual(applied, [{"seen": ["1"]}])
        msgs = list(self.to_bot.glob("msg-*.json"))
        self.assertEqual(len(msgs), 1)
        self.assertEqual(json.loads(msgs[0].read_text(encoding="utf-8"))["text"],
                         "hello")
        self.assertFalse(self.pending.exists())

    def test_recover_pending_completes_rename_and_state(self):
        (self.to_bot / ".tmp-x-0.json").write_text("{}", encoding="utf-8")
        hh_storage.write_json_atomic(self.pending, {
            "items": [{"tmp": ".tmp-x-0.json", "final": "msg-x-0.json"}],
            "state": {"daily_state": {"ok": True}},
        })
        applied = []
        self.assertTrue(self.box.recover_pending(applied.append))
        self.assertTrue((self.to_bot / "msg-x-0.json").exists())
        self.assertFalse((self.to_bot / ".tmp-x-0.json").exists())
        self.assertEqual(applied, [{"daily_state": {"ok": True}}])
        self.assertFalse(self.pending.exists())

    def test_recover_corrupt_pending_renames_to_bad(self):
        self.pending.write_text("{broken", encoding="utf-8")
        self.assertTrue(self.box.recover_pending())
        self.assertTrue((self.root / "pending.bad").exists())
        self.assertFalse(self.pending.exists())

    def test_cleanup_orphan_temps(self):
        orphan = self.to_bot / ".tmp-orphan"
        orphan.write_text("x", encoding="utf-8")
        self.box.cleanup_orphan_temps()
        self.assertFalse(orphan.exists())
        keep = self.to_bot / ".tmp-keep"
        keep.write_text("x", encoding="utf-8")
        hh_storage.write_json_atomic(self.pending, {"items": []})
        self.box.cleanup_orphan_temps()
        self.assertTrue(keep.exists())


if __name__ == "__main__":
    unittest.main()
