#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Офлайн-тесты накопительной сводки hh_summary.py."""
import tempfile
import unittest
from pathlib import Path

import hh_summary as s


class SummaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.reports = self.root / "reports"
        self.reports.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _chunk(self, name, text):
        path = self.reports / name
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        return path

    def test_normalize_and_add_chunk(self):
        empty = s.normalize_summary(None)
        self.assertEqual(empty["chunks"], [])
        self.assertIsNone(empty["opened_at"])
        state = s.add_chunk(empty, self.root / "x" / "a.md", "2026-12-19 21:00",
                            new_search=2, new_recs=1, status_changes=3,
                            new_messages=4)
        self.assertEqual(state["opened_at"], "2026-12-19 21:00")
        self.assertEqual(state["chunks"][0]["file"], "a.md")
        self.assertEqual(state["chunks"][0]["new_search"], 2)
        self.assertEqual(state["chunks"][0]["new_recs"], 1)
        self.assertEqual(state["chunks"][0]["status_changes"], 3)
        self.assertEqual(state["chunks"][0]["new_messages"], 4)
        bad = {"opened_at": None, "chunks": [
            "bad", {"file": "../evil.md"}, {"file": ""},
            {"file": "ok.md", "new_search": "x", "at": 5},
        ], "dropped": "bad"}
        norm = s.normalize_summary(bad)
        self.assertEqual([c["file"] for c in norm["chunks"]], ["evil.md", "ok.md"])
        self.assertEqual(norm["chunks"][1]["new_search"], 0)
        self.assertEqual(norm["dropped"], {"runs": 0, "until": None})

    def test_render_digest_concatenates_in_order(self):
        a = self._chunk("a.md", "# Первый\nстарое\n")
        b = self._chunk("b.md", "# Второй\nновое\n")
        state = s.add_chunk(s.empty_summary(), a, "2026-12-19 15:00", new_search=1)
        state = s.add_chunk(state, b, "2026-12-19 21:00", new_recs=2)
        digest = s.render_digest(state, self.reports, max_bytes=1_000_000,
                                 now_text="2026-12-20 09:00")
        text = digest["text"]
        self.assertLess(text.index("старое"), text.index("новое"))
        self.assertIn("прогонов в сводке: 2", text)
        self.assertIn("вакансий в сводке: 3", text)
        self.assertEqual(digest["totals"]["chunks"], 2)
        self.assertEqual(digest["dropped_total"], 0)
        self.assertNotIn("Сработал лимит", text)

    def test_limit_drops_oldest_and_keeps_newest(self):
        body = "x" * 450
        a = self._chunk("a.md", "A " + body)
        b = self._chunk("b.md", "B " + body)
        c = self._chunk("c.md", "C " + body)
        state = s.empty_summary()
        for i, path in enumerate((a, b, c), 1):
            state = s.add_chunk(state, path, f"2026-12-19 0{i}:00", new_search=1)
        full = s.render_digest(state, self.reports, max_bytes=10_000_000,
                               now_text="2026-12-20 09:00")
        limit = len(full["text"].encode("utf-8")) - 60
        digest = s.render_digest(state, self.reports, max_bytes=limit,
                                 now_text="2026-12-20 09:00")
        self.assertLessEqual(len(digest["text"].encode("utf-8")), limit)
        self.assertNotIn("A " + body, digest["text"])
        self.assertIn("B " + body, digest["text"])
        self.assertIn("C " + body, digest["text"])
        self.assertEqual([c["file"] for c in digest["chunks"]],
                         ["b.md", "c.md"])
        self.assertEqual(digest["dropped_total"], 1)
        self.assertIn("Сработал лимит", digest["text"])
        # файлы в архиве не удаляются
        self.assertTrue(a.exists())

    def test_trim_persists_dropped_counter(self):
        body = "y" * 2000
        a = self._chunk("a.md", "A " + body)
        b = self._chunk("b.md", "B " + body)
        state = s.add_chunk(s.empty_summary(), a, "2026-12-19 15:00")
        state = s.add_chunk(state, b, "2026-12-19 21:00")
        digest = s.render_digest(state, self.reports, max_bytes=4000,
                                 now_text="2026-12-20 09:00")
        self.assertEqual(len(digest["chunks"]), 1)
        self.assertEqual(digest["summary"]["dropped"]["runs"], 1)
        self.assertEqual(digest["summary"]["dropped"]["until"], "2026-12-19 15:00")
        limit = 4000
        # повторная отрисовка уже подрезанного состояния не теряет предупреждение
        again = s.render_digest(digest["summary"], self.reports, max_bytes=limit,
                                now_text="2026-12-20 12:00")
        self.assertIn("Сработал лимит", again["text"])
        self.assertEqual(again["summary"]["dropped"]["runs"], 1)

    def test_single_chunk_truncated_to_limit(self):
        big = self._chunk("big.md", "# Заголовок\n" + ("данные " * 400))
        original = big.read_text(encoding="utf-8")
        state = s.add_chunk(s.empty_summary(), big, "2026-12-19 21:00",
                            new_search=5)
        digest = s.render_digest(state, self.reports, max_bytes=500,
                                 now_text="2026-12-20 09:00")
        self.assertLessEqual(len(digest["text"].encode("utf-8")), 500)
        self.assertTrue(digest["truncated"])
        self.assertIn("обрезан", digest["text"])
        self.assertEqual(big.read_text(encoding="utf-8"), original)

    def test_missing_report_file_is_skipped(self):
        present = self._chunk("ok.md", "ОК-ОТЧЁТ")
        state = s.add_chunk(s.empty_summary(), present, "2026-12-19 21:00")
        state = s.add_chunk(state, self.reports / "gone.md", "2026-12-19 22:00")
        digest = s.render_digest(state, self.reports, max_bytes=1_000_000,
                                 now_text="2026-12-20 09:00")
        self.assertIn("ОК-ОТЧЁТ", digest["text"])
        self.assertIn("Не найдены файлы отчётов: gone.md", digest["text"])
        self.assertEqual([c["file"] for c in digest["chunks"]], ["ok.md"])
        self.assertEqual(digest["missing"], ["gone.md"])


if __name__ == "__main__":
    unittest.main()
