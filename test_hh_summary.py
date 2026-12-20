#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Офлайн-тесты накопительной сводки hh_summary.py."""
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

import hh_summary as s


class SummaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.parts = self.root / "summary_parts"
        self.parts.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _write_part(self, name, payload):
        path = self.parts / name
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        return path

    def test_normalize_and_add_part(self):
        empty = s.normalize_summary(None)
        self.assertEqual(empty["parts"], [])
        self.assertIsNone(empty["opened_at"])
        # старый формат chunks игнорируется
        old = s.normalize_summary({"opened_at": "2026-12-19 21:00",
                                   "chunks": [{"file": "x.md"}], "dropped": {}})
        self.assertEqual(old["parts"], [])
        state = s.add_part(empty, self.root / "x" / "a.json", "2026-12-20 09:00",
                           trigger="scheduled")
        self.assertEqual(state["opened_at"], "2026-12-20 09:00")
        self.assertEqual(state["parts"], [
            {"file": "a.json", "at": "2026-12-20 09:00", "trigger": "scheduled"}])
        bad = {"opened_at": None, "parts": [
            "bad", {"file": "../evil.json"}, {"file": ""},
            {"file": "ok.json", "at": 5, "trigger": "manual"},
        ], "dropped": "bad"}
        norm = s.normalize_summary(bad)
        self.assertEqual([p["file"] for p in norm["parts"]], ["evil.json", "ok.json"])
        self.assertEqual(norm["parts"][1]["at"], "5")
        self.assertEqual(norm["parts"][1]["trigger"], "manual")
        self.assertEqual(norm["dropped"], {"runs": 0, "until": None})
        self.assertEqual(norm["opened_at"], "5")

    def test_write_part_unique_and_json(self):
        started = datetime(2026, 12, 20, 9, 0)
        p1 = s.write_part(self.parts, started, {"at": "2026-12-20 09:00", "n": 1})
        p2 = s.write_part(self.parts, started, {"at": "2026-12-20 09:00", "n": 2})
        self.assertEqual(p1.name, "hh_part_2026-12-20_0900.json")
        self.assertEqual(p2.name, "hh_part_2026-12-20_0900_2.json")
        self.assertEqual(json.loads(p1.read_text(encoding="utf-8"))["n"], 1)
        self.assertEqual(json.loads(p2.read_text(encoding="utf-8"))["n"], 2)
        self.assertFalse(list(self.parts.glob(".tmp-*")))

    def test_render_window_merges_and_keeps_order(self):
        def render(state, parts):
            return "|".join(p["text"] for p in parts) + f"|n={len(state['parts'])}"

        a = self._write_part("a.json", {"text": "A" * 50})
        b = self._write_part("b.json", {"text": "B" * 50})
        state = s.empty_summary()
        state = s.add_part(state, a, "2026-12-20 09:00")
        state = s.add_part(state, b, "2026-12-20 15:00")
        out = s.render_window(state, self.parts, max_bytes=10000, render_fn=render)
        self.assertEqual(out["text"], "A" * 50 + "|" + "B" * 50 + "|n=2")
        self.assertEqual(len(out["parts"]), 2)
        self.assertEqual(out["dropped_total"], 0)
        self.assertEqual(len(out["summary"]["parts"]), 2)

    def test_limit_drops_oldest_fifo_and_persists(self):
        def render(state, parts):
            return "|".join(p["text"] for p in parts) + (
                f"|n={len(state['parts'])}|d={state['dropped']['runs']}")

        state = s.empty_summary()
        for i, label in enumerate(("A", "B", "C"), 1):
            p = self._write_part(f"{label.lower()}.json", {"text": label * 50})
            state = s.add_part(state, p, f"2026-12-20 {i:02d}:00")
        out = s.render_window(state, self.parts, max_bytes=130, render_fn=render)
        self.assertLessEqual(len(out["text"].encode("utf-8")), 130)
        self.assertEqual([p["file"] for p in out["summary"]["parts"]],
                         ["b.json", "c.json"])
        self.assertEqual(out["dropped_total"], 1)
        self.assertEqual(out["dropped_now"][0]["file"], "a.json")
        self.assertEqual(out["summary"]["dropped"]["until"], "2026-12-20 01:00")
        self.assertIn("B" * 50, out["text"])
        self.assertNotIn("A" * 50, out["text"])
        self.assertTrue((self.parts / "a.json").exists())
        # повторная сборка уже подрезанного окна сохраняет предупреждение
        again = s.render_window(out["summary"], self.parts, max_bytes=130,
                                render_fn=render)
        self.assertIn("|d=1", again["text"])
        self.assertEqual(again["dropped_total"], 1)

    def test_single_part_truncated_to_limit(self):
        p = self._write_part("big.json", {"text": "Д" * 500})
        state = s.add_part(s.empty_summary(), p, "2026-12-20 09:00")
        out = s.render_window(
            state, self.parts, max_bytes=128,
            render_fn=lambda st, parts: parts[0]["text"])
        self.assertLessEqual(len(out["text"].encode("utf-8")), 128)
        self.assertTrue(out["truncated"])
        self.assertIn("обрезана по лимиту", out["text"])
        self.assertEqual(len(out["summary"]["parts"]), 1)
        self.assertEqual(p.stat().st_size > 0, True)

    def test_missing_and_corrupt_parts_skipped(self):
        good = self._write_part("ok.json", {"text": "ОК"})
        bad = self.parts / "bad.json"
        bad.write_text("{broken", encoding="utf-8")
        state = s.empty_summary()
        state = s.add_part(state, self.parts / "gone.json", "2026-12-20 09:00")
        state = s.add_part(state, bad, "2026-12-20 10:00")
        state = s.add_part(state, good, "2026-12-20 11:00")
        out = s.render_window(
            state, self.parts, max_bytes=1000,
            render_fn=lambda st, parts: "|".join(p["text"] for p in parts))
        self.assertEqual(out["text"], "ОК")
        self.assertEqual(sorted(out["missing"]), ["bad.json", "gone.json"])
        self.assertEqual([p["file"] for p in out["summary"]["parts"]], ["ok.json"])

    def test_all_parts_missing_gives_empty_result(self):
        state = s.add_part(s.empty_summary(), self.parts / "gone.json",
                           "2026-12-20 09:00")
        out = s.render_window(
            state, self.parts, max_bytes=1000,
            render_fn=lambda st, parts: "SHOULD NOT")
        self.assertEqual(out["text"], "")
        self.assertEqual(out["parts"], [])
        self.assertEqual(out["summary"]["parts"], [])
        self.assertEqual(out["missing"], ["gone.json"])

    def test_truncate_utf8_safe(self):
        text = "Привет-мир-" * 50
        cut = s.truncate_utf8(text, 40, "…")
        self.assertLessEqual(len(cut.encode("utf-8")), 40)
        self.assertTrue(cut.endswith("…"))


if __name__ == "__main__":
    unittest.main()
