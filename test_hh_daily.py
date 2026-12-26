#!/usr/bin/env python3
"""Локальные офлайн-тесты hh_daily.py (сеть не используется)."""
import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest import mock

import hh_scout as hs
import hh_daily as hd
from test_hh_scout import raw_list_item, raw_vacancy


def make_vacancy(vid="10"):
    return hs.site_vacancy(raw_vacancy(vid))


class DailyBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        self.to_bot = self.root / "to_bot"
        self.to_hh = self.root / "to_hh"
        self.data.mkdir()
        self.to_bot.mkdir()
        self.to_hh.mkdir()
        self.saved = {}
        names = [
            "DATA_DIR", "REPORTS_DIR", "SUMMARY_DIR", "DAILY_STATE", "PENDING", "LOCK_PATH",
            "SEEN_PATH", "HISTORY_PATH", "CONFIG_PATH", "COOKIE_PATH",
            "TO_BOT", "TO_HH", "CHAT_ID", "SEARCH_LIMIT", "REC_LIMIT",
            "RETRY_ATTEMPTS", "RETRY_BASE", "RETRY_FACTOR", "RETRY_MAX",
            "SUMMARY_MAX_MB", "SUMMARY_MAX_BYTES",
        ]
        for name in names:
            self.saved[name] = getattr(hd, name)
        hd.DATA_DIR = self.data
        hd.REPORTS_DIR = self.data / "reports"
        hd.SUMMARY_DIR = self.data / "summary_parts"
        hd.DAILY_STATE = self.data / "daily_state.json"
        hd.PENDING = self.data / "pending_delivery.json"
        hd.LOCK_PATH = self.data / "run.lock"
        hd.SEEN_PATH = self.data / "seen.json"
        hd.HISTORY_PATH = self.data / "negotiations_history.json"
        hd.CONFIG_PATH = self.data / "config.json"
        hd.COOKIE_PATH = self.data / "session_cookie.txt"
        hd.TO_BOT = self.to_bot
        hd.TO_HH = self.to_hh
        hd.CHAT_ID = 520238354
        self._old_hs_paths = (hs.SEEN, hs.HISTORY, hs.CONFIG, hs.DATA)
        hs.SEEN = hd.SEEN_PATH
        hs.HISTORY = hd.HISTORY_PATH
        hs.CONFIG = hd.CONFIG_PATH
        hs.DATA = hd.DATA_DIR

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(hd, name, value)
        hs.SEEN, hs.HISTORY, hs.CONFIG, hs.DATA = self._old_hs_paths
        self.tmp.cleanup()


class ScheduleAndRetryTests(unittest.TestCase):
    def test_schedule_parse_and_next_slot(self):
        slots = hd.parse_schedule("15:00, 09:00,21:00")
        self.assertEqual(slots, [(9, 0), (15, 0), (21, 0)])
        tz = timezone(timedelta(hours=3))
        now = datetime(2026, 12, 17, 9, 0, 1, tzinfo=tz)
        self.assertEqual(hd.next_slot_local(now, slots),
                         datetime(2026, 12, 17, 15, 0, tzinfo=tz))
        late = datetime(2026, 12, 17, 21, 30, tzinfo=tz)
        self.assertEqual(hd.next_slot_local(late, slots),
                         datetime(2026, 12, 18, 9, 0, tzinfo=tz))

    def test_backoff_grows_x2(self):
        old_base, old_factor, old_max = hd.RETRY_BASE, hd.RETRY_FACTOR, hd.RETRY_MAX
        try:
            hd.RETRY_BASE, hd.RETRY_FACTOR, hd.RETRY_MAX = 2.0, 2.0, 60.0
            d1 = hd.backoff_delay(1, base=2, factor=2, cap=60)
            d2 = hd.backoff_delay(2, base=2, factor=2, cap=60)
            d3 = hd.backoff_delay(3, base=2, factor=2, cap=60)
            self.assertTrue(2.0 <= d1 <= 2.2)
            self.assertTrue(4.0 <= d2 <= 4.4)
            self.assertTrue(8.0 <= d3 <= 8.8)
        finally:
            hd.RETRY_BASE, hd.RETRY_FACTOR, hd.RETRY_MAX = old_base, old_factor, old_max

    def test_error_classification(self):
        kind, err = hd._classify_error(hs.APIError(429, retry_after=120))
        self.assertEqual(kind, "block")
        self.assertEqual(err.retry_after, 120)
        self.assertEqual(hd._classify_error(hs.APIError(403))[0], "block")
        self.assertEqual(hd._classify_error(hs.APIError(500))[0], "retry")
        self.assertEqual(hd._classify_error(hs.ScoutError(
            "hh.ru показал проверку (CAPTCHA)."))[0], "block")
        self.assertEqual(hd._classify_error(hs.ScoutError(
            "Не удалось подключиться к hh.ru."))[0], "retry")


class MailboxTests(DailyBase):
    def test_deliver_batch_atomic_and_state(self):
        payload = hd.document_payload("hh_daily_test.md", "# report", "caption")
        state = {"daily_state": {"x": 1}, "seen": ["10"], "history": {"topics": {}}}
        self.assertTrue(hd.deliver_batch([payload], state))
        files = list(self.to_bot.glob("msg-*.json"))
        self.assertEqual(len(files), 1)
        saved = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertEqual(saved["type"], "document")
        self.assertEqual(saved["filename"], "hh_daily_test.md")
        self.assertFalse(list(self.to_bot.glob(".tmp-*")))
        self.assertFalse(hd.PENDING.exists())
        self.assertEqual(json.loads(hd.DAILY_STATE.read_text(encoding="utf-8")), {"x": 1})
        self.assertEqual(json.loads(hd.SEEN_PATH.read_text(encoding="utf-8")), ["10"])

    def test_recover_pending_completes_rename_and_state(self):
        tmp_name = ".tmp-x-0.json"
        final_name = "msg-x-0.json"
        (self.to_bot / tmp_name).write_text(json.dumps({"chat_id": 1, "type": "text", "text": "hi"}), encoding="utf-8")
        snapshot = {"daily_state": {"recovered": True}, "seen": ["1"], "history": {"topics": {}}}
        hd.write_json_atomic(hd.PENDING, {
            "items": [{"tmp": tmp_name, "final": final_name}],
            "state": snapshot,
        })
        self.assertTrue(hd.recover_pending())
        self.assertTrue((self.to_bot / final_name).exists())
        self.assertFalse((self.to_bot / tmp_name).exists())
        self.assertFalse(hd.PENDING.exists())
        self.assertEqual(json.loads(hd.DAILY_STATE.read_text(encoding="utf-8")),
                         {"recovered": True})


class _FakeSearchSite:
    def __init__(self, items, vacancies):
        self.items = items
        self.vacancies = vacancies
        self.search_calls = 0

    def search_page(self, query, area, remote_only, page=0, search_field="name"):
        self.search_calls += 1
        return self.items, {}

    def vacancy(self, vid):
        return self.vacancies[vid]


class CollectSearchSortingTests(unittest.TestCase):
    def _site(self, items):
        vacancies = {
            str(i["vacancyId"]): hs.site_vacancy(raw_vacancy(
                str(i["vacancyId"]), name=i["name"],
                area={"name": i["area"]["name"]}, workFormats=["REMOTE"]))
            for i in items
        }
        return _FakeSearchSite(items, vacancies)

    def test_priority_freshness_remote(self):
        items = [
            raw_list_item("101", "Python-разработчик", area="Новосибирск",
                          formats=("REMOTE",), published=300),
            raw_list_item("102", "Python-разработчик", area="Москва",
                          formats=("REMOTE",), published=200),
            raw_list_item("103", "Full-stack Engineer", area="Санкт-Петербург",
                          formats=("REMOTE",), published=100),
            raw_list_item("104", "Стажёр-разработчик", area="Москва",
                          formats=("REMOTE",), published=400),
            raw_list_item("105", "AI-разработчик", area="Екатеринбург",
                          formats=("REMOTE",), published=150),
        ]
        old_queries = hs.DEFAULT_QUERIES
        hs.DEFAULT_QUERIES = ["q"]
        try:
            res = hd.collect_search(self._site(items), set(), set(), 25)
        finally:
            hs.DEFAULT_QUERIES = old_queries
        self.assertEqual(res["errors"], [])
        self.assertEqual([v["id"] for v in res["vacancies"]],
                         ["105", "103", "101", "102", "104"])

    def test_forbidden_vacancy_skipped_without_error(self):
        items = [raw_list_item("101", "Python-разработчик", area="Москва",
                               formats=("REMOTE",), published=100)]
        site = self._site(items)

        def forbidden(vid):
            raise hs.VacancyForbidden("Работодатель ограничил доступ к вакансии.")

        site.vacancy = forbidden
        old_queries = hs.DEFAULT_QUERIES
        hs.DEFAULT_QUERIES = ["q"]
        try:
            res = hd.collect_search(site, set(), set(), 25)
        finally:
            hs.DEFAULT_QUERIES = old_queries
        self.assertEqual(res["errors"], [])
        self.assertEqual(res["vacancies"], [])
        self.assertIsNone(res["block_error"])

    def test_limit_25_kept(self):
        items = [
            raw_list_item(str(200 + i), "Python-разработчик", area="Москва",
                          formats=("REMOTE",), published=1000 - i)
            for i in range(30)
        ]
        old_queries = hs.DEFAULT_QUERIES
        hs.DEFAULT_QUERIES = ["q"]
        try:
            res = hd.collect_search(self._site(items), set(), set(), 25)
        finally:
            hs.DEFAULT_QUERIES = old_queries
        self.assertEqual(len(res["vacancies"]), 25)


class AttachAISectionTests(unittest.TestCase):
    def test_disabled_returns_same(self):
        with mock.patch.object(hd.hh_ai, "enabled", return_value=False):
            self.assertEqual(hd.attach_ai_section("R", {}), "R")

    def test_enabled_delegates_all_new_vacancies(self):
        result = {"new_search": [{"id": "1"}], "new_recs": [{"id": "2"}]}
        with mock.patch.object(hd.hh_ai, "enabled", return_value=True), \
                mock.patch.object(hd.hh_ai, "append_to_report",
                                  return_value="R+AI") as call:
            out = hd.attach_ai_section("R", result)
        self.assertEqual(out, "R+AI")
        call.assert_called_once_with("R", [{"id": "1"}, {"id": "2"}])

    def test_skip_reason_passed_to_append(self):
        result = {"new_search": [{"id": "1"}], "new_recs": []}
        with mock.patch.object(hd.hh_ai, "enabled", return_value=True), \
                mock.patch.object(hd.hh_ai, "append_to_report",
                                  return_value="R+SKIP") as call:
            out = hd.attach_ai_section("R", result, "доступ к hh.ru ограничен")
        self.assertEqual(out, "R+SKIP")
        call.assert_called_once_with("R", [{"id": "1"}],
                                     resume_skip_reason="доступ к hh.ru ограничен")

    def test_resume_block_callback_forwarded(self):
        result = {"new_search": [{"id": "1"}], "new_recs": []}
        cb = lambda exc: None  # noqa: E731
        with mock.patch.object(hd.hh_ai, "enabled", return_value=True), \
                mock.patch.object(hd.hh_ai, "append_to_report",
                                  return_value="R+AI") as call:
            out = hd.attach_ai_section("R", result, None, cb)
        self.assertEqual(out, "R+AI")
        call.assert_called_once_with("R", [{"id": "1"}],
                                     resume_block_callback=cb)

    def test_unexpected_error_keeps_report_with_notice(self):
        with mock.patch.object(hd.hh_ai, "enabled", return_value=True), \
                mock.patch.object(hd.hh_ai, "append_to_report",
                                  side_effect=RuntimeError("boom")), \
                mock.patch.object(hd.hh_ai, "error_section",
                                  return_value="## Рекомендации ИИ\n\nERR"):
            out = hd.attach_ai_section("R", {})
        self.assertTrue(out.startswith("R\n\n"))
        self.assertIn("ERR", out)


class RunTests(DailyBase):
    def _state(self):
        return {
            "last_success_at": None, "last_status_sync_at": None,
            "last_seen_message_ids": {}, "session_alert_hash": None,
            "blocked_until": None, "block_count": 0, "block_alerted": False,
        }

    def test_run_success_delivers_report_and_updates_state(self):
        hd.CONFIG_PATH.write_text(json.dumps({"resume_id": "abc"}), encoding="utf-8")
        vac = make_vacancy("10")
        neg = {
            "ok": True, "block_error": None, "session_error": None, "errors": [],
            "topics": [], "vacancies": {}, "chats": {}, "applied": set(),
            "status_rows": [], "status_changes": [], "new_messages": [],
            "new_chat_markers": {}, "chat_ok": {}, "next_history": {"topics": {}},
        }
        search = {"vacancies": [vac], "ids": {"10"}, "errors": [],
                  "block_error": None, "session_error": None}
        recs = {"vacancies": [], "ids": set(), "errors": [],
                "block_error": None, "session_error": None}
        with mock.patch.object(hd.hs, "session_cookie", return_value="sid=1"), \
                mock.patch.object(hd, "collect_negotiations", return_value=neg), \
                mock.patch.object(hd, "collect_search", return_value=search), \
                mock.patch.object(hd, "collect_recommendations", return_value=recs), \
                contextlib.redirect_stdout(io.StringIO()):
            code = hd.run_locked(trigger="scheduled", dry_run=False)
        self.assertEqual(code, 0)
        files = list(self.to_bot.glob("msg-*.json"))
        self.assertEqual(len(files), 1)
        payload = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertEqual(payload["type"], "document")
        self.assertRegex(payload["filename"], r"^hh_summary_\d{4}-\d{2}-\d{2}_\d{4}\.md$")
        self.assertIn("https://hh.ru/vacancy/10", payload["text"])
        reports = list((self.data / "reports").glob("hh_daily_*.md"))
        self.assertEqual(len(reports), 1)
        st = json.loads(hd.DAILY_STATE.read_text(encoding="utf-8"))
        self.assertEqual(st["block_count"], 0)
        self.assertIsNotNone(st["last_success_at"])
        self.assertEqual(len(st["summary"]["parts"]), 1)
        self.assertEqual(json.loads(hd.SEEN_PATH.read_text(encoding="utf-8")), ["10"])

    def test_run_ai_resume_block_sets_cooldown(self):
        vac = make_vacancy("10")
        neg = {
            "ok": True, "block_error": None, "session_error": None, "errors": [],
            "topics": [], "vacancies": {}, "chats": {}, "applied": set(),
            "status_rows": [], "status_changes": [], "new_messages": [],
            "new_chat_markers": {}, "chat_ok": {}, "next_history": {"topics": {}},
        }
        search = {"vacancies": [vac], "ids": {"10"}, "errors": [],
                  "block_error": None, "session_error": None}
        recs = {"vacancies": [], "ids": set(), "errors": [],
                "block_error": None, "session_error": None}

        def fake_analyze(vacancies, **kwargs):
            cb = kwargs.get("resume_block_callback")
            self.assertIsNotNone(cb)
            cb(hd.hh_ai.hr.ResumeBlocked("доступ к hh.ru ограничен", retry_after=30))
            return {"enabled": True, "provider": "p", "model": "m",
                    "status": "skipped", "reason": "SKIP: доступ к hh.ru ограничен",
                    "total": len(vacancies), "analyzed": 0,
                    "recommendations": [], "notes": [], "diagnostics": [],
                    "errors": []}

        with mock.patch.object(hd.hs, "session_cookie", return_value="sid=1"), \
                mock.patch.object(hd, "collect_negotiations", return_value=neg), \
                mock.patch.object(hd, "collect_search", return_value=search), \
                mock.patch.object(hd, "collect_recommendations", return_value=recs), \
                mock.patch.object(hd.hh_ai, "enabled", return_value=True), \
                mock.patch.object(hd.hh_ai, "analyze_report_part", side_effect=fake_analyze), \
                contextlib.redirect_stdout(io.StringIO()):
            code = hd.run_locked(trigger="scheduled", dry_run=False)
        self.assertEqual(code, 0)
        st = json.loads(hd.DAILY_STATE.read_text(encoding="utf-8"))
        self.assertIsNotNone(st["blocked_until"])
        self.assertEqual(st["block_count"], 1)
        self.assertTrue(st["block_alerted"])
        payloads = [json.loads(p.read_text(encoding="utf-8"))
                    for p in self.to_bot.glob("msg-*.json")]
        self.assertTrue(any(p.get("type") == "document" and "SKIP" in p.get("text", "")
                            for p in payloads))

    def test_run_block_with_vacancies_skips_resume_and_notifies(self):
        vac = make_vacancy("10")
        neg = {
            "ok": True, "block_error": None, "session_error": None, "errors": [],
            "topics": [], "vacancies": {}, "chats": {}, "applied": set(),
            "status_rows": [], "status_changes": [], "new_messages": [],
            "new_chat_markers": {}, "chat_ok": {}, "next_history": {"topics": {}},
        }
        search = {"vacancies": [vac], "ids": {"10"}, "errors": ["x"],
                  "block_error": hd.BlockedError("HTTP 429", retry_after="30"),
                  "session_error": None}
        analyze_calls = []

        def fake_analyze(vacancies, **kwargs):
            analyze_calls.append((list(vacancies or []), dict(kwargs)))
            return {"enabled": True, "provider": "p", "model": "m",
                    "status": "skipped", "reason": "R+SKIP",
                    "total": len(vacancies), "analyzed": 0,
                    "recommendations": [], "notes": [], "diagnostics": [],
                    "errors": []}

        with mock.patch.object(hd.hs, "session_cookie", return_value="sid=1"), \
                mock.patch.object(hd, "collect_negotiations", return_value=neg), \
                mock.patch.object(hd, "collect_search", return_value=search), \
                mock.patch.object(hd.hh_ai, "enabled", return_value=True), \
                mock.patch.object(hd.hh_ai, "analyze_report_part",
                                  side_effect=fake_analyze), \
                contextlib.redirect_stdout(io.StringIO()):
            code = hd.run_locked(trigger="scheduled", dry_run=False)
        self.assertEqual(code, 0)
        self.assertEqual(len(analyze_calls), 1)
        sent_vacancies, kwargs = analyze_calls[0]
        self.assertEqual(len(sent_vacancies), 1)
        skip_reason = kwargs.get("resume_skip_reason") or ""
        self.assertIn("доступ к hh.ru ограничен", skip_reason)
        files = list(self.to_bot.glob("msg-*.json"))
        payloads = [json.loads(p.read_text(encoding="utf-8")) for p in files]
        docs = [p for p in payloads if p.get("type") == "document"]
        self.assertEqual(len(docs), 1)
        self.assertIn("R+SKIP", docs[0]["text"])
        self.assertTrue(any("ограничил доступ" in p.get("text", "")
                            for p in payloads if p.get("type") == "text"))
        st = json.loads(hd.DAILY_STATE.read_text(encoding="utf-8"))
        self.assertIsNotNone(st["blocked_until"])

    def test_run_block_sets_cooldown_and_alert_once(self):
        old_h = hd.BLOCK_BASE_HOURS
        hd.BLOCK_BASE_HOURS = 6.0
        try:
            neg = {
                "ok": False, "block_error": hd.BlockedError("HTTP 403"), "session_error": None,
                "errors": ["Блокировка"], "applied": set(), "status_rows": None,
                "status_changes": [], "new_messages": [], "new_chat_markers": {},
                "chat_ok": {}, "next_history": None,
            }
            search = {"vacancies": [], "ids": set(), "errors": [],
                      "block_error": None, "session_error": None}
            with mock.patch.object(hd.hs, "session_cookie", return_value="sid=1"), \
                    mock.patch.object(hd, "collect_negotiations", return_value=neg), \
                    mock.patch.object(hd, "collect_search", return_value=search), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hd.run_locked(trigger="scheduled"), 0)
            st = json.loads(hd.DAILY_STATE.read_text(encoding="utf-8"))
            self.assertIsNotNone(st["blocked_until"])
            self.assertEqual(st["block_count"], 1)
            self.assertTrue(st["block_alerted"])
            first_msgs = list(self.to_bot.glob("msg-*.json"))
            self.assertEqual(len(first_msgs), 1)
            alert = json.loads(first_msgs[0].read_text(encoding="utf-8"))
            self.assertEqual(alert["type"], "text")
            self.assertIn("ограничил доступ", alert["text"])
        finally:
            hd.BLOCK_BASE_HOURS = old_h


class CumulativeSummaryTests(DailyBase):
    def setUp(self):
        super().setUp()
        hd.CONFIG_PATH.write_text(json.dumps({"resume_id": "abc"}), encoding="utf-8")

    def _neg_empty(self):
        return {
            "ok": True, "block_error": None, "session_error": None, "errors": [],
            "topics": [], "vacancies": {}, "chats": {}, "applied": set(),
            "status_rows": [], "status_changes": [], "new_messages": [],
            "new_chat_markers": {}, "chat_ok": {}, "next_history": {"topics": {}},
        }

    def _search(self, *vids):
        vacancies = [make_vacancy(v) for v in vids]
        return {"vacancies": vacancies, "ids": {str(v) for v in vids},
                "errors": [], "block_error": None, "session_error": None}

    def _run(self, trigger="scheduled", vids=(), neg=None):
        before = set(self.to_bot.glob("msg-*.json"))
        neg = neg if neg is not None else self._neg_empty()
        search = self._search(*vids)
        recs = {"vacancies": [], "ids": set(), "errors": [],
                "block_error": None, "session_error": None}
        with mock.patch.object(hd.hs, "session_cookie", return_value="sid=1"), \
                mock.patch.object(hd, "collect_negotiations", return_value=neg), \
                mock.patch.object(hd, "collect_search", return_value=search), \
                mock.patch.object(hd, "collect_recommendations", return_value=recs), \
                contextlib.redirect_stdout(io.StringIO()):
            code = hd.run_locked(trigger=trigger, dry_run=False)
        self.assertEqual(code, 0)
        files = sorted(set(self.to_bot.glob("msg-*.json")) - before)
        return [json.loads(p.read_text(encoding="utf-8")) for p in files]

    def test_scheduled_accumulates_until_manual_reset(self):
        p1 = self._run("scheduled", ("10",))
        self.assertEqual(len(p1), 1)
        self.assertRegex(p1[0]["filename"], r"^hh_summary_.*\.md$")
        self.assertIn("# HH Scout — накопленная сводка", p1[0]["text"])
        self.assertIn("https://hh.ru/vacancy/10", p1[0]["text"])
        self.assertEqual(p1[0]["text"].count("## Новые вакансии"), 1)
        st = json.loads(hd.DAILY_STATE.read_text(encoding="utf-8"))
        self.assertEqual(len(st["summary"]["parts"]), 1)
        self.assertTrue(st["summary"]["parts"][0]["file"].startswith("hh_part_"))
        self.assertTrue((hd.SUMMARY_DIR / st["summary"]["parts"][0]["file"]).exists())
        self.assertEqual(len(list((self.data / "reports").glob("hh_daily_*.md"))), 1)

        p2 = self._run("scheduled", ("20",))
        self.assertEqual(len(p2), 1)
        self.assertRegex(p2[0]["filename"], r"^hh_summary_.*\.md$")
        self.assertEqual(p2[0]["text"].count("# HH Scout — накопленная сводка"), 1)
        self.assertEqual(p2[0]["text"].count("## Новые вакансии"), 1)
        self.assertEqual(p2[0]["text"].count("## Текущие статусы откликов"), 1)
        self.assertIn("https://hh.ru/vacancy/10", p2[0]["text"])
        self.assertIn("https://hh.ru/vacancy/20", p2[0]["text"])
        st = json.loads(hd.DAILY_STATE.read_text(encoding="utf-8"))
        self.assertEqual(len(st["summary"]["parts"]), 2)

        # без новых данных плановый прогон присылает общий документ как напоминание
        p3 = self._run("scheduled", ())
        self.assertEqual(len(p3), 1)
        self.assertEqual(p3[0]["type"], "document")
        self.assertIn("новых данных нет", p3[0]["caption"])
        self.assertIn("https://hh.ru/vacancy/10", p3[0]["text"])
        self.assertIn("https://hh.ru/vacancy/20", p3[0]["text"])
        self.assertEqual(p3[0]["text"].count("## Новые вакансии"), 1)
        st = json.loads(hd.DAILY_STATE.read_text(encoding="utf-8"))
        self.assertEqual(len(st["summary"]["parts"]), 2)

        # /hh присылает всё накопленное + свежее и после доставки закрывает окно
        p4 = self._run("manual", ("30",))
        self.assertEqual(len(p4), 1)
        for vid in ("10", "20", "30"):
            self.assertIn(f"https://hh.ru/vacancy/{vid}", p4[0]["text"])
        self.assertIn("закрываю окно (/hh)", p4[0]["caption"])
        self.assertEqual(p4[0]["text"].count("## Новые вакансии"), 1)
        st = json.loads(hd.DAILY_STATE.read_text(encoding="utf-8"))
        self.assertEqual(st["summary"]["parts"], [])
        self.assertIsNone(st["summary"]["opened_at"])

        # следующий плановый прогон начинает окно заново
        p5 = self._run("scheduled", ("40",))
        self.assertEqual(len(p5), 1)
        self.assertRegex(p5[0]["filename"], r"^hh_summary_.*\.md$")
        self.assertIn("https://hh.ru/vacancy/40", p5[0]["text"])
        self.assertNotIn("https://hh.ru/vacancy/10", p5[0]["text"])
        st = json.loads(hd.DAILY_STATE.read_text(encoding="utf-8"))
        self.assertEqual(len(st["summary"]["parts"]), 1)

        seen = set(json.loads(hd.SEEN_PATH.read_text(encoding="utf-8")))
        self.assertTrue({"10", "20", "30", "40"} <= seen)

    def test_ai_analysis_cached_and_merged_without_repeat(self):
        calls = []

        def fake_analyze(vacancies, **kwargs):
            ids = [str(v.get("id") or "") for v in vacancies]
            calls.append(ids)
            recs = []
            for vid in ids:
                recs.append({
                    "vacancy_id": vid, "category": "recommend",
                    "why_fit": f"why-{vid}", "gaps": "gaps", "risks": "risks",
                    "questions": ["q1"], "cover_letter": f"letter-{vid}",
                })
            return {
                "enabled": True, "provider": "p", "model": "m",
                "status": "analyzed", "reason": None,
                "total": len(ids), "analyzed": len(ids),
                "recommendations": recs, "notes": [], "diagnostics": [],
                "errors": [],
            }

        with mock.patch.object(hd.hh_ai, "enabled", return_value=True), \
                mock.patch.object(hd.hh_ai, "analyze_report_part",
                                  side_effect=fake_analyze):
            p1 = self._run("scheduled", ("10",))
            p2 = self._run("scheduled", ("20",))
            p3 = self._run("scheduled", ())
        self.assertEqual(calls, [["10"], ["20"]])
        self.assertEqual(p1[0]["text"].count("## Рекомендации ИИ"), 1)
        self.assertIn("why-10", p1[0]["text"])
        self.assertNotIn("why-20", p1[0]["text"])
        self.assertEqual(p2[0]["text"].count("## Рекомендации ИИ"), 1)
        self.assertIn("why-10", p2[0]["text"])
        self.assertIn("why-20", p2[0]["text"])
        self.assertIn("letter-10", p2[0]["text"])
        self.assertIn("letter-20", p2[0]["text"])
        self.assertEqual(p3[0]["text"].count("## Рекомендации ИИ"), 1)
        self.assertIn("why-10", p3[0]["text"])
        self.assertIn("why-20", p3[0]["text"])

    def test_ai_pending_recovers_only_unprocessed_and_clears_old_errors(self):
        first_calls = []

        def fake_first(vacancies, **kwargs):
            ids = [str(v.get("id") or "") for v in vacancies]
            first_calls.append(ids)
            return {
                "enabled": True, "provider": "p", "model": "m",
                "status": "analyzed", "reason": None,
                "total": len(ids), "analyzed": 2,
                "analyzed_ids": ids[:2], "unprocessed_ids": ids[2:],
                "recommendations": [{
                    "vacancy_id": ids[0], "category": "recommend",
                    "why_fit": "why-10", "gaps": "g", "risks": "r",
                    "questions": [], "cover_letter": "letter-10"}],
                "notes": [], "diagnostics": [],
                "errors": ["вакансия 30: Expecting ',' delimiter"],
            }

        with mock.patch.object(hd.hh_ai, "enabled", return_value=True), \
                mock.patch.object(hd.hh_ai, "analyze_report_part",
                                  side_effect=fake_first):
            p1 = self._run("scheduled", ("10", "20", "30"))
        self.assertEqual(first_calls, [["10", "20", "30"]])
        self.assertIn("2 из 3", p1[0]["text"])
        self.assertIn("Expecting", p1[0]["text"])
        st = json.loads(hd.DAILY_STATE.read_text(encoding="utf-8"))
        self.assertEqual(len(st["ai_pending"]), 1)
        self.assertEqual(st["ai_pending"][0]["vacancy_id"], "30")
        part_file = st["ai_pending"][0]["part"]

        second_calls = []

        def fake_second(vacancies, **kwargs):
            ids = [str(v.get("id") or "") for v in vacancies]
            second_calls.append(ids)
            return {
                "enabled": True, "provider": "p", "model": "m",
                "status": "analyzed", "reason": None,
                "total": 1, "analyzed": 1,
                "analyzed_ids": ["30"], "unprocessed_ids": [],
                "recommendations": [{
                    "vacancy_id": "30", "category": "recommend",
                    "why_fit": "why-30", "gaps": "g", "risks": "r",
                    "questions": [], "cover_letter": "letter-30"}],
                "notes": [], "diagnostics": [], "errors": [],
            }

        with mock.patch.object(hd.hh_ai, "enabled", return_value=True), \
                mock.patch.object(hd.hh_ai, "analyze_report_part",
                                  side_effect=fake_second):
            p2 = self._run("scheduled", ())
        self.assertEqual(second_calls, [["30"]])
        self.assertIn("3 из 3", p2[0]["text"])
        self.assertNotIn("Expecting", p2[0]["text"])
        self.assertIn("why-10", p2[0]["text"])
        self.assertIn("why-30", p2[0]["text"])
        st = json.loads(hd.DAILY_STATE.read_text(encoding="utf-8"))
        self.assertEqual(st["ai_pending"], [])
        part = json.loads((hd.SUMMARY_DIR / part_file).read_text(encoding="utf-8"))
        self.assertEqual(part["ai"]["analyzed_ids"], ["10", "20", "30"])
        self.assertEqual(part["ai"]["unprocessed_ids"], [])
        self.assertEqual(part["ai"]["errors"], [])
        self.assertEqual([r["vacancy_id"] for r in part["ai"]["recommendations"]],
                         ["10", "30"])

    def test_discover_legacy_part_pending_and_recover(self):
        part_name = "hh_part_2026-12-25_1500.json"
        hd.SUMMARY_DIR.mkdir(parents=True, exist_ok=True)
        rec10 = {"vacancy_id": "10", "category": "recommend",
                 "why_fit": "why-10", "gaps": "g", "risks": "r",
                 "questions": [], "cover_letter": "letter-10"}
        part = {
            "at": "2026-12-25 15:00",
            "new_search": [make_vacancy("10"), make_vacancy("20")],
            "new_recs": [],
            "ai": {
                "enabled": True, "provider": "p", "model": "m",
                "status": "analyzed", "total": 2, "analyzed": 1,
                "recommendations": [rec10],
                "errors": ["не удалось разобрать JSON ответа модели: Expecting ',' delimiter"],
                "notes": [], "diagnostics": [],
            },
        }
        path = hd.SUMMARY_DIR / part_name
        path.write_text(json.dumps(part, ensure_ascii=False), encoding="utf-8")
        state = {
            "summary": {"opened_at": "2026-12-25 15:00",
                        "parts": [{"file": part_name, "at": "2026-12-25 15:00",
                                   "trigger": "scheduled"}],
                        "dropped": {"runs": 0, "until": None}},
            "ai_pending": [],
        }
        pending = hd._discover_ai_pending(state)
        self.assertEqual([(p["part"], p["vacancy_id"]) for p in pending],
                         [(part_name, "20")])
        calls = []

        def fake(vacancies, **kwargs):
            ids = [str(v.get("id") or "") for v in vacancies]
            calls.append(ids)
            return {
                "enabled": True, "provider": "p", "model": "m",
                "status": "analyzed", "reason": None,
                "total": 1, "analyzed": 1,
                "analyzed_ids": ["20"], "unprocessed_ids": [],
                "recommendations": [{
                    "vacancy_id": "20", "category": "recommend",
                    "why_fit": "why-20", "gaps": "g", "risks": "r",
                    "questions": [], "cover_letter": "letter-20"}],
                "notes": [], "diagnostics": [], "errors": [],
            }

        with mock.patch.object(hd.hh_ai, "enabled", return_value=True), \
                mock.patch.object(hd.hh_ai, "analyze_report_part", side_effect=fake):
            remaining, changed = hd._recover_ai_pending(state, pending, None, None)
        self.assertEqual(calls, [["20"]])
        self.assertEqual(remaining, [])
        self.assertTrue(changed)
        updated = json.loads(path.read_text(encoding="utf-8"))
        ai = updated["ai"]
        self.assertEqual(ai["analyzed"], 2)
        self.assertEqual(ai["analyzed_ids"], ["10", "20"])
        self.assertEqual(ai["unprocessed_ids"], [])
        self.assertEqual(ai["errors"], [])
        self.assertEqual([r["vacancy_id"] for r in ai["recommendations"]],
                         ["10", "20"])

    def _status_row(self, vid, title="Инженер автоматизации"):
        return {
            "vid": vid, "title": title, "company": "ООО Ромашка",
            "vacancy": {"name": title, "company": {"name": "ООО Ромашка"}},
            "topic": {"creationTime": "2026-12-20T10:00:00+03:00"},
            "status": "RESPONSE",
            "status_label": "Отклик отправлен / в рассмотрении",
            "archived": False, "has_reply": False, "reply_checked": True,
            "last_reply": "ответа пока нет",
        }

    def test_applied_recommendation_marked_and_not_reoffered(self):
        calls = []

        def fake_analyze(vacancies, **kwargs):
            ids = [str(v.get("id") or "") for v in vacancies]
            calls.append(ids)
            recs = [{
                "vacancy_id": vid, "category": "recommend",
                "why_fit": f"why-{vid}", "gaps": "gaps", "risks": "risks",
                "questions": ["q1"], "cover_letter": f"letter-{vid}",
            } for vid in ids]
            return {
                "enabled": True, "provider": "p", "model": "m",
                "status": "analyzed", "reason": None,
                "total": len(ids), "analyzed": len(ids),
                "recommendations": recs, "notes": [], "diagnostics": [],
                "errors": [],
            }

        with mock.patch.object(hd.hh_ai, "enabled", return_value=True), \
                mock.patch.object(hd.hh_ai, "analyze_report_part",
                                  side_effect=fake_analyze):
            self._run("scheduled", ("10",))
            neg = self._neg_empty()
            neg.update({"applied": {"10"},
                        "status_rows": [self._status_row("10")]})
            p2 = self._run("scheduled", ("20",), neg=neg)
            neg_all = self._neg_empty()
            neg_all.update({"applied": {"10", "20"},
                            "status_rows": [self._status_row("10"),
                                            self._status_row("20")]})
            p3 = self._run("scheduled", (), neg=neg_all)
        self.assertEqual(calls, [["10"], ["20"]])
        text = p2[0]["text"]
        self.assertEqual(text.count("## Рекомендации ИИ"), 1)
        self.assertIn("Отклик уже отправлен", text)
        self.assertNotIn("why-10", text)
        self.assertNotIn("letter-10", text)
        self.assertIn("why-20", text)
        self.assertIn("letter-20", text)
        applied_block = text.split("### Отклик уже отправлен", 1)[1]
        self.assertIn("https://hh.ru/vacancy/10", applied_block)
        self.assertNotIn("why-10", applied_block)
        text3 = p3[0]["text"]
        self.assertIn("Новых активных рекомендаций нет", text3)
        self.assertNotIn("letter-10", text3)
        self.assertNotIn("letter-20", text3)
        self.assertNotIn("why-20", text3)
        self.assertNotIn("Подходящих вакансий не найдено", text3)

    def test_unified_document_dedups_status_changes_and_messages(self):
        def msg(mid, text):
            return {"id": mid, "time": f"2026-12-20 10:0{mid}",
                    "author": "Работодатель (работодатель)", "text": text,
                    "buttons": [], "vid": "10",
                    "title": "Инженер автоматизации", "company": "ООО Ромашка"}

        def change(code, status):
            return {"time": "2026-12-20 10:00", "vid": "10",
                    "title": "Инженер автоматизации", "company": "ООО Ромашка",
                    "status": status, "code": code}

        neg1 = self._neg_empty()
        neg1.update({"status_changes": [change("C1", "Событие-1")],
                     "new_messages": [msg(1, "MSG-1")]})
        p1 = self._run("scheduled", ("10",), neg=neg1)
        self.assertIn("MSG-1", p1[0]["text"])
        neg2 = self._neg_empty()
        neg2.update({"status_changes": [change("C1", "Событие-1"),
                                        change("C2", "Событие-2")],
                     "new_messages": [msg(1, "MSG-1"), msg(2, "MSG-2")]})
        p2 = self._run("scheduled", (), neg=neg2)
        text = p2[0]["text"]
        self.assertEqual(text.count("# HH Scout — накопленная сводка"), 1)
        self.assertEqual(text.count("## Изменения статусов за период"), 1)
        self.assertNotIn("## Изменения статусов за сутки", text)
        self.assertEqual(text.count("## Новые сообщения работодателей"), 1)
        self.assertEqual(text.count("MSG-1"), 1)
        self.assertEqual(text.count("MSG-2"), 1)
        self.assertEqual(text.count("Событие-1"), 1)
        self.assertEqual(text.count("Событие-2"), 1)

    def test_manual_without_accumulation_keeps_note(self):
        p = self._run("manual", ())
        self.assertEqual(len(p), 1)
        self.assertEqual(p[0]["type"], "text")
        self.assertIn("новых вакансий и изменений нет", p[0]["text"])
        st = json.loads(hd.DAILY_STATE.read_text(encoding="utf-8"))
        self.assertEqual(st["summary"]["parts"], [])

    def test_manual_without_new_data_returns_accumulated_and_clears(self):
        self._run("scheduled", ("10",))
        p = self._run("manual", ())
        self.assertEqual(len(p), 1)
        self.assertEqual(p[0]["type"], "document")
        self.assertIn("https://hh.ru/vacancy/10", p[0]["text"])
        self.assertIn("закрываю окно (/hh)", p[0]["caption"])
        st = json.loads(hd.DAILY_STATE.read_text(encoding="utf-8"))
        self.assertEqual(st["summary"]["parts"], [])

    def test_summary_limit_drops_oldest_and_keeps_seen(self):
        p1 = self._run("scheduled", ("10",))
        one_bytes = len(p1[0]["text"].encode("utf-8"))
        hd.SUMMARY_MAX_BYTES = max(one_bytes + 450, 500)
        p2 = self._run("scheduled", ("20",))
        self.assertEqual(len(p2), 1)
        self.assertRegex(p2[0]["filename"], r"^hh_summary_.*\.md$")
        self.assertNotIn("https://hh.ru/vacancy/10", p2[0]["text"])
        self.assertIn("https://hh.ru/vacancy/20", p2[0]["text"])
        self.assertIn("Сработал лимит", p2[0]["text"])
        st = json.loads(hd.DAILY_STATE.read_text(encoding="utf-8"))
        self.assertEqual(len(st["summary"]["parts"]), 1)
        self.assertTrue(st["summary"]["parts"][0]["file"].startswith("hh_part_"))
        self.assertEqual(st["summary"]["dropped"]["runs"], 1)
        self.assertIsNotNone(st["summary"]["dropped"]["until"])
        seen = set(json.loads(hd.SEEN_PATH.read_text(encoding="utf-8")))
        self.assertTrue({"10", "20"} <= seen)
        # /hh сбрасывает и счётчик вытесненных прогонов
        self._run("manual", ())
        st = json.loads(hd.DAILY_STATE.read_text(encoding="utf-8"))
        self.assertEqual(st["summary"]["dropped"]["runs"], 0)
        self.assertEqual(st["summary"]["parts"], [])


class ArchiveCheckTests(DailyBase):
    def _site_state(self):
        return {
            "applicantNegotiations": {"topicList": [
                {"id": 1, "vacancyId": 10,
                 "creationTime": "2026-12-19T10:00:00+03:00",
                 "lastState": "RESPONSE", "discardReason": None,
                 "lastModified": "2026-12-19T10:00:00+03:00"},
                {"id": 2, "vacancyId": 20,
                 "creationTime": "2026-12-19T11:00:00+03:00",
                 "lastState": "DISCARD", "discardReason": "DISCARD_BY_EMPLOYER",
                 "lastModified": "2026-12-19T11:00:00+03:00"},
            ]},
            "vacanciesShort": {"vacanciesList": [
                {"vacancyId": 10, "name": "Python-разработчик",
                 "company": {"name": "ООО Пример"}},
                {"vacancyId": 20, "name": "Инженер",
                 "company": {"name": "ООО Второй"}},
            ]},
        }

    def test_collect_marks_archive_and_adds_event_once(self):
        state_data = self._site_state()

        class FakeSite:
            def fetch(self, url, cookie=None):
                return "RAW"

            def state(self, raw):
                return state_data

        calls = []

        def fake_archived(site, vid, cookie=None):
            calls.append(str(vid))
            return str(vid) == "10"

        prev_state = {"last_seen_message_ids": {},
                      "last_status_sync_at": "2026-12-19 21:00:00",
                      "archived_vacancies": {}}
        with mock.patch.object(hd.hs, "vacancy_archived", side_effect=fake_archived):
            out = hd.collect_negotiations(FakeSite(), "sid=1", prev_state,
                                          datetime(2026, 12, 20, 9, 0))
        self.assertTrue(out["ok"])
        self.assertEqual(out["errors"], [])
        self.assertEqual(calls, ["10", "20"])
        rows = {r["vid"]: r for r in out["status_rows"]}
        self.assertEqual(rows["10"]["status"], "В рассмотрении (ждём ответа)")
        self.assertEqual(rows["10"]["status_label"], "Архив без ответа")
        self.assertTrue(rows["10"]["archived"])
        self.assertEqual(rows["20"]["status"], "Отказ работодателя")
        self.assertEqual(rows["20"]["status_label"], "Отказ работодателя")
        self.assertFalse(rows["20"]["archived"])
        self.assertEqual(out["newly_archived"], ["10"])
        self.assertEqual(out["archived_vacancies"],
                         {"10": "2026-12-20 09:00"})
        archived_events = [c for c in out["status_changes"]
                           if c["vid"] == "10" and c["code"] == "ARCHIVED"]
        self.assertEqual(len(archived_events), 1)
        self.assertEqual(archived_events[0]["status"], "Вакансия в архиве")
        codes = [e["code"] for e in out["next_history"]["topics"]["1"]["events"]]
        self.assertEqual(codes, ["RESPONSE", "ARCHIVED"])

        # второй прогон: вакансию 10 восстановили (archived=False) — признак снимается
        hd.HISTORY_PATH.write_text(json.dumps(out["next_history"], ensure_ascii=False),
                                   encoding="utf-8")
        calls2 = []

        def fake_archived2(site, vid, cookie=None):
            calls2.append(str(vid))
            return False

        prev_state2 = {"last_seen_message_ids": {},
                       "last_status_sync_at": "2026-12-20 09:00:00",
                       "archived_vacancies": out["archived_vacancies"]}
        with mock.patch.object(hd.hs, "vacancy_archived", side_effect=fake_archived2):
            out2 = hd.collect_negotiations(FakeSite(), "sid=1", prev_state2,
                                           datetime(2026, 12, 20, 10, 0))
        self.assertEqual(calls2, ["10", "20"])
        self.assertEqual(out2["newly_archived"], [])
        self.assertEqual(out2["restored_archived"], ["10"])
        self.assertEqual(out2["archived_vacancies"], {})
        rows2 = {r["vid"]: r for r in out2["status_rows"]}
        self.assertEqual(rows2["10"]["status"], "В рассмотрении (ждём ответа)")
        self.assertEqual(rows2["10"]["status_label"], "В рассмотрении (ждём ответа)")
        self.assertFalse(rows2["10"]["archived"])
        self.assertEqual([c for c in out2["status_changes"]
                          if c["code"] == "ARCHIVED"], [])
        codes2 = [e["code"] for e in out2["next_history"]["topics"]["1"]["events"]]
        self.assertEqual(codes2, ["RESPONSE", "ARCHIVED"])

    def test_archived_vacancy_with_employer_reply_not_without_reply(self):
        state_data = {"applicantNegotiations": {"topicList": [
            {"id": 1, "vacancyId": 10, "chatId": 100,
             "creationTime": "2026-12-19T10:00:00+03:00",
             "lastState": "RESPONSE", "discardReason": None,
             "lastModified": "2026-12-19T10:00:00+03:00"},
        ]}, "vacanciesShort": {"vacanciesList": [
            {"vacancyId": 10, "name": "Python-разработчик",
             "company": {"name": "ООО Пример"}},
        ]}}

        class ChatFakeSite:
            def fetch(self, url, cookie=None):
                return "RAW"

            def state(self, raw):
                return state_data

        chat_data = {"chat": {"currentParticipantId": "1", "messages": {"items": [
            {"id": 1, "participantId": "1",
             "creationTime": "2026-12-19T10:00:00+03:00", "text": "Мой отклик"},
            {"id": 2, "participantId": "2",
             "participantDisplay": {"name": "Работодатель"},
             "creationTime": "2026-12-20T12:00:00+03:00", "text": "Здравствуйте!"},
        ], "hasMore": False}}}
        prev_state = {"last_seen_message_ids": {},
                      "last_status_sync_at": "2026-12-20 12:30:00",
                      "archived_vacancies": {"10": "2026-12-19 21:00"}}
        with mock.patch.object(hd.hs, "vacancy_archived", return_value=True), \
                mock.patch.object(hd.hs, "fetch_chat_data", return_value=chat_data):
            out = hd.collect_negotiations(ChatFakeSite(), "sid=1", prev_state,
                                          datetime(2026, 12, 20, 13, 0))
        self.assertTrue(out["ok"])
        self.assertEqual(out["newly_archived"], [])
        self.assertEqual(out["archived_vacancies"],
                         {"10": "2026-12-19 21:00"})
        row = out["status_rows"][0]
        self.assertTrue(row["archived"])
        self.assertTrue(row["reply_checked"])
        self.assertEqual(row["status"], "В рассмотрении (ждём ответа)")
        self.assertEqual(row["status_label"], "В рассмотрении (ждём ответа)")
        self.assertNotEqual(row["status_label"], "Архив без ответа")
        self.assertTrue(any(m["vid"] == "10" for m in out["new_messages"]))

    def test_service_chat_events_skipped_but_marker_updated(self):
        state_data = {"applicantNegotiations": {"topicList": [
            {"id": 1, "vacancyId": 10, "chatId": 100,
             "creationTime": "2026-12-19T10:00:00+03:00",
             "lastState": "RESPONSE", "discardReason": None,
             "lastModified": "2026-12-19T10:00:00+03:00"},
        ]}, "vacanciesShort": {"vacanciesList": [
            {"vacancyId": 10, "name": "Python-разработчик",
             "company": {"name": "ООО Пример"}},
        ]}}

        class FakeSite:
            def fetch(self, url, cookie=None):
                return "RAW"

            def state(self, raw):
                return state_data

        chat_data = {"chat": {"currentParticipantId": "1", "messages": {"items": [
            {"id": 1, "participantId": "1", "text": "Мой отклик",
             "creationTime": "2026-12-19T10:00:00+03:00"},
            {"id": 2, "participantId": "2", "text": "Старое сообщение",
             "participantDisplay": {"name": "Анастасия"},
             "creationTime": "2026-12-19T11:00:00+03:00"},
            {"id": 3, "participantId": "2", "text": "Новое сообщение",
             "participantDisplay": {"name": "Анастасия"},
             "creationTime": "2026-12-21T19:00:00+03:00"},
            {"id": 4, "participantId": "2", "text": "",
             "type": "PARTICIPANT_JOINED", "hasContent": False,
             "participantDisplay": {"name": "Анастасия"},
             "creationTime": "2026-12-21T18:47:49+03:00"},
            {"id": 5, "participantId": "2", "text": "",
             "type": "PARTICIPANT_LEFT", "hasContent": False,
             "participantDisplay": {"name": "Анастасия"},
             "creationTime": "2026-12-21T18:47:49+03:00"},
        ]}}}
        prev_state = {"last_seen_message_ids": {"100": 2},
                      "last_status_sync_at": "2026-12-21 09:00:00",
                      "archived_vacancies": {}}
        with mock.patch.object(hd.hs, "fetch_chat_data", return_value=chat_data), \
                mock.patch.object(hd.hs, "vacancy_archived", return_value=False):
            out = hd.collect_negotiations(FakeSite(), "sid=1", prev_state,
                                          datetime(2026, 12, 21, 21, 0))
        self.assertTrue(out["ok"])
        self.assertEqual([m["id"] for m in out["new_messages"]], [3])
        self.assertEqual(out["new_messages"][0]["text"], "Новое сообщение")
        self.assertEqual(out["new_chat_markers"]["100"], 5)
        row = out["status_rows"][0]
        self.assertTrue(row["has_reply"])
        self.assertIn("Новое сообщение", row["last_reply"])

    def test_service_event_not_counted_as_employer_reply(self):
        state_data = {"applicantNegotiations": {"topicList": [
            {"id": 1, "vacancyId": 10, "chatId": 100,
             "creationTime": "2026-12-19T10:00:00+03:00",
             "lastState": "RESPONSE", "discardReason": None,
             "lastModified": "2026-12-19T10:00:00+03:00"},
        ]}, "vacanciesShort": {"vacanciesList": [
            {"vacancyId": 10, "name": "Python-разработчик",
             "company": {"name": "ООО Пример"}},
        ]}}

        class FakeSite:
            def fetch(self, url, cookie=None):
                return "RAW"

            def state(self, raw):
                return state_data

        chat_data = {"chat": {"currentParticipantId": "1", "messages": {"items": [
            {"id": 1, "participantId": "1", "text": "Мой отклик",
             "creationTime": "2026-12-19T10:00:00+03:00"},
            {"id": 2, "participantId": "2", "text": "",
             "type": "PARTICIPANT_JOINED", "hasContent": False,
             "participantDisplay": {"name": "Анастасия"},
             "creationTime": "2026-12-21T18:47:49+03:00"},
        ]}}}
        prev_state = {"last_seen_message_ids": {},
                      "last_status_sync_at": "2026-12-21 09:00:00",
                      "archived_vacancies": {}}
        with mock.patch.object(hd.hs, "fetch_chat_data", return_value=chat_data), \
                mock.patch.object(hd.hs, "vacancy_archived", return_value=True):
            out = hd.collect_negotiations(FakeSite(), "sid=1", prev_state,
                                          datetime(2026, 12, 21, 21, 0))
        self.assertTrue(out["ok"])
        self.assertEqual(out["new_messages"], [])
        self.assertEqual(out["new_chat_markers"]["100"], 2)
        row = out["status_rows"][0]
        self.assertTrue(row["archived"])
        self.assertTrue(row["reply_checked"])
        self.assertFalse(row["has_reply"])
        self.assertEqual(row["last_reply"], "ответа пока нет")
        self.assertEqual(row["status_label"], "Архив без ответа")

    def test_unverified_chat_does_not_mark_without_reply(self):
        state_data = {"applicantNegotiations": {"topicList": [
            {"id": 1, "vacancyId": 10, "chatId": 100,
             "creationTime": "2026-12-19T10:00:00+03:00",
             "lastState": "RESPONSE", "discardReason": None,
             "lastModified": "2026-12-19T10:00:00+03:00"},
        ]}, "vacanciesShort": {"vacanciesList": [
            {"vacancyId": 10, "name": "Python-разработчик",
             "company": {"name": "ООО Пример"}},
        ]}}

        class BrokenChatSite:
            def fetch(self, url, cookie=None):
                return "RAW"

            def state(self, raw):
                return state_data

        prev_state = {"last_seen_message_ids": {},
                      "last_status_sync_at": "2026-12-20 12:30:00",
                      "archived_vacancies": {}}
        with mock.patch.object(hd.hs, "fetch_chat_data",
                               side_effect=hd.hs.APIError(500)), \
                mock.patch.object(hd.hs, "vacancy_archived", return_value=True):
            out = hd.collect_negotiations(BrokenChatSite(), "sid=1", prev_state,
                                          datetime(2026, 12, 20, 13, 0))
        self.assertTrue(out["ok"])
        self.assertEqual(out["archived_vacancies"],
                         {"10": "2026-12-20 13:00"})
        row = out["status_rows"][0]
        self.assertTrue(row["archived"])
        self.assertFalse(row["reply_checked"])
        self.assertEqual(row["status"], "В рассмотрении (ждём ответа)")
        self.assertEqual(row["status_label"], "В рассмотрении (ждём ответа)")
        self.assertTrue(out["errors"])

    def test_missing_history_topic_kept_and_marked_archived(self):
        state_data = {"applicantNegotiations": {"topicList": [
            {"id": 1, "vacancyId": 10,
             "creationTime": "2026-12-20T10:00:00+03:00",
             "lastState": "RESPONSE", "discardReason": None,
             "lastModified": "2026-12-20T10:00:00+03:00"},
        ]}, "vacanciesShort": {"vacanciesList": [
            {"vacancyId": 10, "name": "Python-разработчик",
             "company": {"name": "ООО Пример"}},
        ]}}

        class FakeSite:
            def fetch(self, url, cookie=None):
                return "RAW"

            def state(self, raw):
                return state_data

        history = {"topics": {
            "2": {"topic_id": "2", "vacancy_id": "30",
                  "title": "AI Automation Engineer", "company": "AYA Group",
                  "events": [{"time": "2026-12-19 10:00",
                              "status": "Отклик отправлен / в рассмотрении",
                              "code": "RESPONSE"}]},
            "3": {"topic_id": "3", "vacancy_id": "40",
                  "title": "Инженер", "company": "ООО Второй",
                  "events": [{"time": "2026-12-19 11:00",
                              "status": "Отклик отправлен / в рассмотрении",
                              "code": "RESPONSE"}]},
        }}
        hd.HISTORY_PATH.write_text(json.dumps(history, ensure_ascii=False),
                                   encoding="utf-8")
        calls = []

        def fake_archived(site, vid, cookie=None):
            calls.append(str(vid))
            return str(vid) == "30"

        prev_state = {"last_seen_message_ids": {},
                      "last_status_sync_at": "2026-12-21 09:00:00",
                      "archived_vacancies": {}}
        with mock.patch.object(hd.hs, "vacancy_archived", side_effect=fake_archived):
            out = hd.collect_negotiations(FakeSite(), "sid=1", prev_state,
                                          datetime(2026, 12, 21, 15, 0))
        self.assertTrue(out["ok"])
        self.assertEqual(calls, ["10", "30", "40"])
        rows = {r["vid"]: r for r in out["status_rows"]}
        self.assertEqual(set(rows), {"10", "30", "40"})
        self.assertEqual(rows["30"]["title"], "AI Automation Engineer")
        self.assertEqual(rows["30"]["company"], "AYA Group")
        self.assertTrue(rows["30"]["archived"])
        self.assertEqual(rows["30"]["status"], "В рассмотрении (ждём ответа)")
        # чат недоступен (топика нет в списке) -> «Архив без ответа» не ставим
        self.assertEqual(rows["30"]["status_label"], "В рассмотрении (ждём ответа)")
        self.assertIn("отсутствует в списке HH", rows["30"]["last_reply"])
        self.assertFalse(rows["40"]["archived"])
        self.assertEqual(rows["40"]["status_label"], "В рассмотрении (ждём ответа)")
        self.assertEqual(out["newly_archived"], ["30"])
        self.assertEqual(out["archived_vacancies"], {"30": "2026-12-21 15:00"})
        self.assertTrue({"10", "30", "40"} <= out["applied"])
        archived_events = [c for c in out["status_changes"]
                           if c["vid"] == "30" and c["code"] == "ARCHIVED"]
        self.assertEqual(len(archived_events), 1)
        self.assertEqual(archived_events[0]["status"], "Вакансия в архиве")
        self.assertEqual([c for c in out["status_changes"] if c["vid"] == "40"], [])
        codes = [e["code"] for e in out["next_history"]["topics"]["2"]["events"]]
        self.assertEqual(codes, ["RESPONSE", "ARCHIVED"])

    def test_full_run_success_with_archived_vacancies(self):
        hd.CONFIG_PATH.write_text(json.dumps({"resume_id": "abc"}), encoding="utf-8")
        vac = make_vacancy("99")
        neg = {
            "ok": True, "block_error": None, "session_error": None, "errors": [],
            "topics": [], "vacancies": {}, "chats": {}, "applied": set(),
            "status_rows": [{
                "vid": "10", "title": "Python-разработчик",
                "company": "ООО Пример", "vacancy": {}, "topic": {},
                "status": "В рассмотрении (ждём ответа)",
                "status_label": "Архив без ответа",
                "archived": True, "has_reply": False, "reply_checked": True,
                "last_reply": "ответа пока нет",
            }],
            "status_changes": [{
                "time": "2026-12-20 14:00", "vid": "10",
                "title": "Python-разработчик", "company": "ООО Пример",
                "status": "Вакансия в архиве", "code": "ARCHIVED",
            }],
            "new_messages": [], "new_chat_markers": {}, "chat_ok": {},
            "next_history": {"topics": {}},
            "archived_vacancies": {"10": "2026-12-20 14:00"},
            "newly_archived": ["10"], "restored_archived": [],
        }
        search = {"vacancies": [vac], "ids": {"99"}, "errors": [],
                  "block_error": None, "session_error": None}
        recs = {"vacancies": [], "ids": set(), "errors": [],
                "block_error": None, "session_error": None}
        with mock.patch.object(hd.hs, "session_cookie", return_value="sid=1"), \
                mock.patch.object(hd, "collect_negotiations", return_value=neg), \
                mock.patch.object(hd, "collect_search", return_value=search), \
                mock.patch.object(hd, "collect_recommendations", return_value=recs), \
                contextlib.redirect_stdout(io.StringIO()):
            code = hd.run_locked(trigger="scheduled", dry_run=False)
        self.assertEqual(code, 0)
        st = json.loads(hd.DAILY_STATE.read_text(encoding="utf-8"))
        self.assertEqual(st["archived_vacancies"], {"10": "2026-12-20 14:00"})
        docs = [json.loads(p.read_text(encoding="utf-8"))
                for p in self.to_bot.glob("msg-*.json")]
        docs = [p for p in docs if p.get("type") == "document"]
        self.assertEqual(len(docs), 1)
        self.assertIn("| Архив без ответа | архив |", docs[0]["text"])
        self.assertIn("Вакансия в архиве", docs[0]["text"])

    def test_archive_checks_skipped_after_chat_block(self):
        state_data = {"applicantNegotiations": {"topicList": [
            {"id": 1, "vacancyId": 10, "chatId": 100,
             "creationTime": "2026-12-19T10:00:00+03:00",
             "lastState": "RESPONSE", "discardReason": None,
             "lastModified": "2026-12-19T10:00:00+03:00"},
        ]}, "vacanciesShort": {"vacanciesList": [
            {"vacancyId": 10, "name": "Python-разработчик",
             "company": {"name": "ООО Пример"}},
        ]}}

        class BlockedSite:
            def fetch(self, url, cookie=None):
                return "RAW"

            def state(self, raw):
                return state_data

        prev_state = {"last_seen_message_ids": {},
                      "last_status_sync_at": "2026-12-20 12:30:00",
                      "archived_vacancies": {}}
        with mock.patch.object(hd.hs, "fetch_chat_data",
                               side_effect=hd.BlockedError("HTTP 403")), \
                mock.patch.object(hd.hs, "vacancy_archived") as arch:
            out = hd.collect_negotiations(BlockedSite(), "sid=1", prev_state,
                                          datetime(2026, 12, 20, 13, 0))
        self.assertFalse(arch.called)
        self.assertIsNotNone(out["block_error"])
        self.assertTrue(out["ok"])

    def test_forbidden_vacancy_does_not_block_collection(self):
        state_data = {"applicantNegotiations": {"topicList": [
            {"id": 1, "vacancyId": 10, "chatId": 100,
             "creationTime": "2026-12-22T17:35:00+03:00",
             "lastState": "RESPONSE", "discardReason": None,
             "lastModified": "2026-12-22T17:35:00+03:00"},
        ]}, "vacanciesShort": {"vacanciesList": [
            {"vacancyId": 10, "name": "Backend-разработчик (Python)",
             "company": {"name": "ООО Пример"}},
        ]}}

        class FakeSite:
            def fetch(self, url, cookie=None):
                return "RAW"

            def state(self, raw):
                return state_data

        chat_data = {"chat": {"currentParticipantId": "1", "messages": {"items": [
            {"id": 1, "participantId": "1", "text": "Мой отклик",
             "creationTime": "2026-12-22T17:35:00+03:00"},
        ]}}}
        prev_state = {"last_seen_message_ids": {},
                      "last_status_sync_at": "2026-12-23 09:00:00",
                      "archived_vacancies": {}}
        with mock.patch.object(hd.hs, "fetch_chat_data", return_value=chat_data), \
                mock.patch.object(hd.hs, "vacancy_archived", return_value="forbidden"):
            out = hd.collect_negotiations(FakeSite(), "sid=1", prev_state,
                                          datetime(2026, 12, 23, 15, 0))
        self.assertTrue(out["ok"])
        self.assertIsNone(out["block_error"])
        self.assertEqual(out["errors"], [])
        self.assertEqual(out["newly_archived"], [])
        self.assertEqual(out["archived_vacancies"], {})
        row = out["status_rows"][0]
        self.assertEqual(row["vid"], "10")
        self.assertFalse(row["archived"])
        self.assertEqual(row["status_label"], "В рассмотрении (ждём ответа)")

    def test_build_report_archive_column_keeps_refusal(self):
        result = {"new_search": [], "new_recs": [],
                  "status_changes": [], "new_messages": []}
        rows = [
            {"vid": "10", "title": "V1", "company": "C1", "vacancy": {},
             "topic": {}, "status": "В рассмотрении (ждём ответа)",
             "status_label": "Архив без ответа", "archived": True,
             "has_reply": False, "last_reply": "ответа пока нет"},
            {"vid": "20", "title": "V2", "company": "C2", "vacancy": {},
             "topic": {}, "status": "Отказ работодателя",
             "status_label": "Отказ работодателя", "archived": True,
             "has_reply": True, "last_reply": "—"},
        ]
        md = hd.build_report(
            result, datetime(2026, 12, 20, 9, 0), "scheduled", False, [],
            None, None, rows, [], [], {}, len(rows), True)
        self.assertIn("| № | Вакансия | Компания | Зарплата | Формат | Отклик | Статус | Архив | Последний ответ |", md)
        self.assertIn("| Архив без ответа | архив |", md)
        self.assertIn("| Отказ работодателя | архив |", md)


if __name__ == "__main__":
    unittest.main()
