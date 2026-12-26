#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Офлайн-тесты ИИ-анализа (без сети, HH и Telegram)."""
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import hh_ai as ai
import hh_resume as hr
import hh_scout as hs
from test_hh_scout import raw_vacancy


def resume_state():
    return {"account": {"firstName": "Иван", "middleName": "Иванович",
                        "lastName": "Иванов", "email": "hidden@example.com",
                        "phone": "+7 900 000-00-00"},
            "applicantResumes": [
        {"title": [{"string": "Инженер-электрик"}],
         "_attributes": {"hash": "oldhash", "id": "11", "lastEditTime": 1000}},
        {"title": [{"string": "Python-разработчик (backend)"}],
         "_attributes": {"hash": "pyhash1", "id": "22", "lastEditTime": 2000}},
        {"title": [{"string": "Python-разработчик / AI-агенты"}],
         "_attributes": {"hash": "pyhash2", "id": "33", "lastEditTime": 3000}},
    ]}


RESUME_HTML = """<!doctype html><html><head><title>hh</title></head><body>
<h1>Python-разработчик / AI-агенты</h1>
<div data-qa="resume-block-title-position">Python-разработчик / AI-агенты</div>
<div data-qa="resume-block-salary">100 000 ₽ на руки · Удалённо</div>
<div data-qa="resume-about-card">Иванов Иван Иванович. Python-разработчик. Почта: test@example.com,
телефон +7 999 123-45-67. Telegram: @ivan_petrov, https://t.me/ivan_petrov, https://vk.com/ivan.petrov,
GitHub: https://github.com/example. Паспорт: 4500 123456. Посмотреть всё</div>
<div data-qa="profile-experience-company-card">ООО Пример 2 года Инженер-разработчик
Апрель 2023 — сейчас. Разработка на Python, Linux, Docker, API. Telegram-бот для заявок.</div>
<div data-qa="profile-experience-company-card">Собственные проекты 2 года
Python, FastAPI, SQL.</div>
<div data-qa="resume-list-card-education">Образование Университет 2021 · Высшее Посмотреть всё</div>
<div data-qa="skills-card"><span data-qa="skill-tag-1">Python</span>
<span data-qa="skill-tag-2">SQL</span><span data-qa="skill-tag-3">Linux</span></div>
<div data-qa="resume-contacts-phone">Мобильный телефон +7 900 000-00-01</div>
<div data-qa="resume-contact-email">secret@example.com</div>
<script>var x = "не текст резюме";</script>
</body></html>"""


REPORT_MD = """# HH Daily — 2026-12-18 09:00 (МСК)

- Новых вакансий: 2

## Новые вакансии

### Обычный поиск HH

## 1. Full-stack Engineer (AI-Native / Vibe Coding)

- Компания: ООО Пример
- Ссылка: https://hh.ru/vacancy/990000001
- Город: Москва
- Адрес: Москва, Тестовая улица, 1, метро Тестовая
- Зарплата: Не указана
- Формат: Удалённо
- Опыт: Нет опыта
- Занятость: Полная занятость
- График: 5/2
- Дата публикации: 2026-12-17T12:00:00+03:00
- Ключевые навыки: Python, FastAPI

### Описание работодателя

Разработка AI-native сервисов. Полное описание вакансии.
Вторая строка описания.

---

## 2. Инженер по автоматизации

- Компания: ООО Ромашка
- Ссылка: https://hh.ru/vacancy/990000002
- Город: Санкт-Петербург
- Зарплата: от 80 000 RUR
- Формат: Удалённо
- Опыт: От 1 года до 3 лет
- Занятость: Полная занятость
- График: Гибкий график
- Дата публикации: 2026-12-16T10:00:00+03:00
- Ключевые навыки: Python, SQL

### Описание работодателя

Автоматизация процессов и интеграция систем.

---

## Текущие статусы откликов

| № | Вакансия | Компания |
|---|---|---|
| 1 | [Пример](https://hh.ru/vacancy/990000099) | Ромашка |
"""


def make_config(**over):
    cfg = ai.AIConfig(
        enabled=True,
        provider="opencode-go",
        base_url=ai.DEFAULT_BASE_URL,
        model="glm-5.3-flash",
        api_key="test-key",
        preferences_path="",
        usage_path="",
        timeout=30,
        total_timeout=60,
        batch_size=5,
        max_vacancies=0,
        max_output_tokens=1000,
        max_input_chars=0,
        run_token_limit=0,
        month_token_limit=0,
        run_cost_limit=0.0,
        month_cost_limit=0.0,
        price_input_per_mtok=0.15,
        price_output_per_mtok=0.50,
    )
    for key, value in over.items():
        setattr(cfg, key, value)
    return cfg


class ResumeTests(unittest.TestCase):
    def test_choose_resume(self):
        state = resume_state()
        # без config.resume_id берётся самое свежее резюме
        self.assertEqual(hr.choose_resume_from_state(state)["key"], "pyhash2")
        # совпадение по hash/id из config.resume_id — независимо от названия резюме
        self.assertEqual(hr.choose_resume_from_state(state, "pyhash1")["key"], "pyhash1")
        self.assertEqual(hr.choose_resume_from_state(state, "oldhash")["key"], "oldhash")
        self.assertEqual(hr.choose_resume_from_state(state, "11")["key"], "oldhash")
        self.assertEqual(hr.choose_resume_from_state(state, "")["key"], "pyhash2")
        # неизвестный resume_id — fallback на самое свежее
        self.assertEqual(hr.choose_resume_from_state(state, "missing")["key"], "pyhash2")
        # одно резюме с любым названием (не только «Python») выбирается без ошибки
        single = {"applicantResumes": [state["applicantResumes"][0]]}
        self.assertEqual(hr.choose_resume_from_state(single)["key"], "oldhash")
        # нет резюме -> ошибка
        with self.assertRaises(hr.ResumeError):
            hr.choose_resume_from_state({"applicantResumes": []})

    def test_parse_resume_html_and_sanitizer(self):
        profile = hr.parse_resume_html(RESUME_HTML)
        self.assertEqual(profile["title"], "Python-разработчик / AI-агенты")
        self.assertEqual(profile["conditions"], "100 000 ₽ на руки · Удалённо")
        self.assertIn("Python-разработчик", profile["about"])
        blob = json.dumps(profile, ensure_ascii=False)
        for secret in ("test@example.com", "000-00-01", "secret@example.com",
                       "Иванов", "Иван", "ivan_petrov", "t.me", "vk.com",
                       "github.com", "4500 123456", "не текст резюме"):
            self.assertNotIn(secret, blob, secret)
        self.assertIn("[ФИО скрыто]", profile["about"])
        self.assertEqual(len(profile["experience"]), 2)
        self.assertIn("Python, Linux, Docker, API", profile["experience"][0])
        # профессиональная фраза «Telegram-бот» не должна считаться Telegram-идентификатором
        self.assertIn("Telegram-бот", profile["experience"][0])
        self.assertEqual(len(profile["education"]), 1)
        self.assertIn("Университет 2021", profile["education"][0])
        self.assertEqual(profile["skills"], ["Python", "SQL", "Linux"])

    def test_parse_resume_html_names_from_state(self):
        profile = hr.parse_resume_html(
            RESUME_HTML.replace("Иванов Иван Иванович.", "Петров Пётр Петрович."),
            names=hr.known_names_from_states(resume_state()))
        blob = json.dumps(profile, ensure_ascii=False)
        self.assertNotIn("Петров", blob)
        self.assertNotIn("Пётр", blob)

    def test_normalize_resume_fixture_whitelist(self):
        raw = {"title": "Инженер", "about": "Пишу на Python. test@example.com",
               "experience": ["Опыт 1"], "education": "Вуз", "skills": ["Python"],
               "email": "x@example.com", "phone": "+7 999 000-00-00", "name": "Иван",
               "resume_id": "secret-hash", "cookie": "sid=secret"}
        profile = hr.normalize_resume_profile(raw, names=["Петров Пётр"])
        self.assertEqual(set(profile), {"title", "conditions", "about", "experience",
                                        "education", "skills"})
        self.assertNotIn("email", profile)
        self.assertNotIn("resume_id", profile)
        self.assertNotIn("cookie", profile)
        self.assertEqual(profile["education"], ["Вуз"])
        self.assertNotIn("test@example.com", profile["about"])

    def test_known_names_and_pii_scrub(self):
        names = hr.known_names_from_states(resume_state())
        self.assertIn("Иванов", names)
        text = hr.scrub_contacts(
            "Петров Пётр Петрович, @petr_tg, https://t.me/petr, vk.com/petr, "
            "mail petr@example.com, тел. +7 900 111-22-33, ИНН: 123456789012, "
            "опыт: Telegram-бот на Python", names=["Петров", "Пётр"])
        for secret in ("Петров", "Пётр", "petr_tg", "t.me", "vk.com",
                       "petr@example.com", "111-22-33", "123456789012"):
            self.assertNotIn(secret, text)
        self.assertIn("Telegram-бот на Python", text)

    def test_fetch_resume_profile_uses_state_and_page(self):
        calls = []

        class FakeSite:
            base = "https://hh.ru"
            def fetch(self, url, cookie=None):
                calls.append(url)
                if url.endswith("/applicant/resumes"):
                    from test_hh_scout import page_with_state
                    return page_with_state(resume_state())
                return RESUME_HTML

        cfg = {"resume_id": "pyhash1"}
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            profile = hr.fetch_resume_profile(site=FakeSite(), cookie="sid=1",
                                              config_path=cfg_path)
        self.assertEqual(profile["title"], "Python-разработчик / AI-агенты")
        self.assertEqual(calls, ["https://hh.ru/applicant/resumes",
                                 "https://hh.ru/resume/pyhash1"])
        self.assertNotIn("Иванов", json.dumps(profile, ensure_ascii=False))
        self.assertNotIn("pyhash1", json.dumps(profile, ensure_ascii=False))

    def test_fetch_resume_profile_cookie_bad_page(self):
        class FakeSite:
            base = "https://hh.ru"
            def fetch(self, url, cookie=None):
                return "<html><body>login</body></html>"
        with self.assertRaises(hr.ResumeError):
            hr.fetch_resume_profile(site=FakeSite(), cookie="sid=1")

    def test_fetch_resume_blocked_429_no_second_request(self):
        calls = []

        class FakeSite:
            base = "https://hh.ru"
            def fetch(self, url, cookie=None):
                calls.append(url)
                raise hs.APIError(429, retry_after="60")
        with self.assertRaises(hr.ResumeBlocked) as ctx:
            hr.fetch_resume_profile(site=FakeSite(), cookie="sid=1")
        self.assertEqual(calls, ["https://hh.ru/applicant/resumes"])
        self.assertEqual(ctx.exception.retry_after, "60")

    def test_fetch_resume_blocked_captcha_html(self):
        calls = []

        class FakeSite:
            base = "https://hh.ru"
            def fetch(self, url, cookie=None):
                calls.append(url)
                return "<html><body>captcha robot check</body></html>"
        with self.assertRaises(hr.ResumeBlocked):
            hr.fetch_resume_profile(site=FakeSite(), cookie="sid=1")
        self.assertEqual(len(calls), 1)

    def test_fetch_resume_blocked_on_second_request(self):
        calls = []

        class FakeSite:
            base = "https://hh.ru"
            def fetch(self, url, cookie=None):
                calls.append(url)
                if url.endswith("/applicant/resumes"):
                    from test_hh_scout import page_with_state
                    return page_with_state(resume_state())
                raise hs.ScoutError(
                    "hh.ru вернул HTTP 403 (ограничение доступа или проверка). Сбор остановлен.")
        with self.assertRaises(hr.ResumeBlocked):
            hr.fetch_resume_profile(site=FakeSite(), cookie="sid=1")
        self.assertEqual(len(calls), 2)

    def test_fetch_resume_captcha_on_second_page(self):
        calls = []

        class FakeSite:
            base = "https://hh.ru"
            def fetch(self, url, cookie=None):
                calls.append(url)
                if url.endswith("/applicant/resumes"):
                    from test_hh_scout import page_with_state
                    return page_with_state(resume_state())
                return "<html><body>captcha</body></html>"
        with self.assertRaises(hr.ResumeBlocked):
            hr.fetch_resume_profile(site=FakeSite(), cookie="sid=1")
        self.assertEqual(len(calls), 2)


class ReportParsingTests(unittest.TestCase):
    def test_records_from_report_md(self):
        records = ai.records_from_report_md(REPORT_MD)
        self.assertEqual([r["id"] for r in records], ["990000001", "990000002"])
        first = records[0]
        self.assertEqual(first["title"], "Full-stack Engineer (AI-Native / Vibe Coding)")
        self.assertEqual(first["employer"], "ООО Пример")
        self.assertEqual(first["url"], "https://hh.ru/vacancy/990000001")
        self.assertEqual(first["area"], "Москва")
        self.assertEqual(first["city"], "Москва")
        self.assertEqual(first["office_address"],
                         "Москва, Тестовая улица, 1, метро Тестовая")
        self.assertEqual(first["metro_stations"], ["Тестовая"])
        self.assertEqual(first["work_format"], "Удалённо")
        self.assertIn("Разработка AI-native сервисов", first["description"])
        self.assertIn("Вторая строка описания.", first["description"])
        self.assertNotIn("---", first["description"])
        self.assertEqual(records[1]["salary"], "от 80 000 RUR")
        self.assertEqual(records[1]["city"], "Санкт-Петербург")
        self.assertEqual(records[1]["office_address"], "")
        self.assertEqual(records[1]["metro_stations"], [])

    def test_vacancy_record_geography(self):
        base = {
            "id": "555", "name": "Python-разработчик",
            "employer": {"name": "ООО Пример"}, "area": {"name": "Москва"},
            "address": {"raw": "Москва, ул. Тестовая, 1"},
            "_metro": [{"name": "Тестовая", "coord": (55.62, 37.60)}],
            "salary": None, "work_format": [{"name": "Гибрид"}],
            "experience": {"name": "Нет опыта"},
            "employment_form": {"name": "Полная занятость"},
            "work_schedule_by_days": [{"name": "5/2"}],
            "published_at": "2026-12-18", "key_skills": [],
            "description": "<p>Разработка на Python</p>",
        }
        rec = ai.vacancy_record(base)
        self.assertEqual(rec["city"], "Москва")
        self.assertEqual(rec["office_address"], "Москва, ул. Тестовая, 1")
        self.assertEqual(rec["metro_stations"], ["Тестовая"])
        # нет координат/адреса/метро — пустые поля, без выдумывания
        bare = dict(base, address={}, _metro=[])
        rec2 = ai.vacancy_record(bare)
        self.assertEqual(rec2["office_address"], "")
        self.assertEqual(rec2["metro_stations"], [])
        # явное упоминание метро в адресе тоже извлекается
        by_addr = dict(base, address={"raw": "Москва, ул. Вторая, 2, метро Тестовая"},
                       _metro=[])
        rec3 = ai.vacancy_record(by_addr)
        self.assertEqual(rec3["metro_stations"], ["Тестовая"])

    def test_vacancy_record_cleans_html(self):
        v = hs.site_vacancy(raw_vacancy(
            "123", name="Python-разработчик",
            description="<p>Обязанности:</p><ul><li>Писать код на Python</li></ul>"))
        rec = ai.vacancy_record(v)
        self.assertEqual(rec["id"], "123")
        self.assertEqual(rec["url"], "https://hh.ru/vacancy/123")
        self.assertNotIn("<p>", rec["description"])
        self.assertIn("Писать код на Python", rec["description"])
        self.assertIn("city", rec)
        self.assertIn("office_address", rec)
        self.assertIn("metro_stations", rec)

    def test_build_user_prompt_contains_full_data(self):
        records = ai.records_from_report_md(REPORT_MD)
        resume = hr.normalize_resume_profile({"title": "Python-разработчик",
                                              "about": "Опыт", "skills": ["Python"],
                                              "resume_id": "secret-resume-hash",
                                              "cookie": "sid=secret-cookie"})
        prompt = ai.build_user_prompt("КРИТЕРИИ-ТЕСТ", resume, records[:1], "nonce42")
        self.assertNotIn("secret-resume-hash", prompt)
        self.assertNotIn("secret-cookie", prompt)
        self.assertIn("КРИТЕРИИ-ТЕСТ", prompt)
        self.assertIn("resume-nonce42", prompt)
        self.assertIn("vacancies-nonce42", prompt)
        self.assertIn("990000001", prompt)
        self.assertIn("Вторая строка описания.", prompt)
        self.assertIn('"city":"Москва"', prompt)
        self.assertIn('"office_address":"Москва, Тестовая улица, 1, метро Тестовая"', prompt)
        self.assertIn('"metro_stations":["Тестовая"]', prompt)
        self.assertIn("recommendations", prompt)
        self.assertNotIn("990000002", prompt)
        self.assertNotIn("test@example.com", prompt)
        # геоданные отсутствуют — не подставлять выдуманные значения
        prompt2 = ai.build_user_prompt("K", resume, records[1:2], "nonce43")
        self.assertIn('"office_address":""', prompt2)
        self.assertIn('"metro_stations":[]', prompt2)


class ModelResponseTests(unittest.TestCase):
    def test_parse_response_fenced_and_unknown(self):
        content = "```json\n" + json.dumps({
            "recommendations": [
                {"vacancy_id": "10", "category": "recommend", "why_fit": "Подходит",
                 "gaps": "Мало опыта", "risks": "Нет команды",
                 "questions": ["Какая команда?"], "cover_letter": "Здравствуйте!"},
                {"vacancy_id": "99", "category": "recommend", "why_fit": "Чужая"},
                {"vacancy_id": "11", "category": "clarify", "why_fit": "Возможно",
                 "questions": "Удалённо?\nЕсть ли команда?", "cover_letter": "Текст"},
            ]
        }, ensure_ascii=False) + "\n```"
        parsed = ai.parse_model_response(content, {"10", "11"})
        self.assertEqual(set(parsed), {"10", "11"})
        self.assertEqual(parsed["10"]["category"], "recommend")
        self.assertEqual(parsed["11"]["category"], "clarify")
        self.assertEqual(parsed["11"]["questions"], ["Удалённо?", "Есть ли команда?"])

    def test_damaged_and_truncated_json_are_model_json_errors(self):
        for content in (
                '{"recommendations": [',
                '{"recommendations": [{"vacancy_id": "1", "category": "recommend", '
                '"why_fit": "x"'):
            with self.assertRaises(ai.ModelJSONError):
                ai.parse_model_response(content, {"1"})

    def test_parse_response_errors(self):
        with self.assertRaises(ai.AIError):
            ai.parse_model_response("не JSON", {"1"})
        with self.assertRaises(ai.AIError):
            ai.parse_model_response(json.dumps({"recommendations": [
                {"vacancy_id": "999", "why_fit": "x"}]}), {"1"})

    def test_strict_categories_and_partial_valid(self):
        content = json.dumps({"recommendations": [
            {"vacancy_id": "1", "category": "recommend", "why_fit": "Подходит"},
            {"vacancy_id": "2", "category": "clarify", "why_fit": "Уточнить"},
            {"vacancy_id": "3", "why_fit": "Нет категории"},
            {"vacancy_id": "4", "category": "maybe", "why_fit": "Неизвестная"},
            {"vacancy_id": "5", "category": "needs_clarification", "why_fit": "Синоним"},
            {"vacancy_id": "6", "category": None, "why_fit": "Пустая"},
            {"vacancy_id": "7", "category": " secret@example.com ", "why_fit": "Мусор"},
            {"vacancy_id": "999", "category": "recommend", "why_fit": "Чужая"},
            "не объект",
        ]}, ensure_ascii=False)
        diag = []
        parsed = ai.parse_model_response(
            content, {"1", "2", "3", "4", "5", "6", "7"}, diagnostics=diag)
        self.assertEqual(set(parsed), {"1", "2"})
        self.assertEqual(parsed["1"]["category"], "recommend")
        self.assertEqual(parsed["2"]["category"], "clarify")
        text = " | ".join(diag)
        self.assertIn("недопустимая/отсутствующая категория: 5", text)
        self.assertIn("неизвестный vacancy_id: 1", text)
        self.assertIn("некорректный элемент: 1", text)
        # сырые значения из ответа (потенциально PII) не попадают в диагностику
        self.assertNotIn("secret@example.com", text)
        self.assertNotIn("maybe", text)

    def test_all_invalid_categories_raise(self):
        content = json.dumps({"recommendations": [
            {"vacancy_id": "1", "category": "maybe"},
            {"vacancy_id": "2"},
        ]})
        diag = []
        with self.assertRaises(ai.AIError):
            ai.parse_model_response(content, {"1", "2"}, diagnostics=diag)
        self.assertTrue(diag)

    def test_system_prompt_requests_big_experience(self):
        self.assertIn("большой опыт", ai.SYSTEM_PROMPT)
        self.assertNotIn("16 лет", ai.SYSTEM_PROMPT)


class AnalyzeTests(unittest.TestCase):
    def _records(self, n=3):
        return [{"id": str(i), "title": f"Python-разработчик {i}",
                 "employer": "Компания", "url": f"https://hh.ru/vacancy/{i}",
                 "area": "Москва", "city": "Москва",
                 "office_address": "", "metro_stations": [],
                 "salary": "Не указана", "work_format": "Удалённо",
                 "experience": "Не указан", "employment": "Полная занятость",
                 "schedule": "5/2", "published": "2026-12-18",
                 "key_skills": "Python", "description": f"Описание вакансии {i}"}
                for i in range(1, n + 1)]

    def _cfg(self, **over):
        return make_config(**over)

    @staticmethod
    def _recs_json(ids):
        return json.dumps({"recommendations": [
            {"vacancy_id": vid, "category": "recommend", "why_fit": "Хорошо",
             "gaps": "—", "risks": "—", "questions": [], "cover_letter": "Письмо"}
            for vid in ids]}, ensure_ascii=False)

    def test_malformed_json_retried_then_succeeds(self):
        records = self._records(4)
        calls = []
        responses = [
            {"content": '{"recommendations": [{"vacancy_id": "1", ',
             "usage": {"prompt_tokens": 10, "completion_tokens": 5},
             "finish_reason": "length"},
            {"content": self._recs_json(["1"]),
             "usage": {"prompt_tokens": 10, "completion_tokens": 5},
             "finish_reason": "stop"},
            {"content": self._recs_json(["3"]),
             "usage": {"prompt_tokens": 10, "completion_tokens": 5},
             "finish_reason": "stop"},
        ]

        def fake_chat(messages, timeout):
            user = messages[1]["content"]
            ids = [r["id"] for r in records if f'"id":"{r["id"]}"' in user]
            calls.append(ids)
            return responses[len(calls) - 1]

        cfg = self._cfg(batch_size=2, json_retries=1)
        with tempfile.TemporaryDirectory() as td:
            result = ai.analyze_vacancies(
                records, {"title": "x"}, "K", cfg, chat_fn=fake_chat,
                usage=ai.UsageTracker(Path(td) / "u.json", persist=False))
        self.assertEqual(calls, [["1", "2"], ["1", "2"], ["3", "4"]])
        self.assertEqual(result["analyzed"], 4)
        self.assertEqual(result["analyzed_ids"], ["1", "2", "3", "4"])
        self.assertEqual(result["unprocessed_ids"], [])
        self.assertEqual([r["vacancy_id"] for r in result["recommendations"]], ["1", "3"])
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["usage"]["requests"], 3)

    def test_truncated_json_splits_batch_to_singles(self):
        records = self._records(2)
        calls = []

        def fake_chat(messages, timeout):
            user = messages[1]["content"]
            ids = [r["id"] for r in records if f'"id":"{r["id"]}"' in user]
            calls.append(ids)
            if len(ids) > 1:
                return {"content": '{"recommendations": [{"vacancy_id": "2", '
                                   '"category": "recommend"',
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                        "finish_reason": "length"}
            return {"content": self._recs_json([ids[0]]),
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                    "finish_reason": "stop"}

        cfg = self._cfg(batch_size=2, json_retries=1)
        result = ai.analyze_vacancies(records, {"title": "x"}, "K", cfg, chat_fn=fake_chat)
        self.assertEqual(calls, [["1", "2"], ["1", "2"], ["1"], ["2"]])
        self.assertEqual(result["analyzed"], 2)
        self.assertEqual(result["analyzed_ids"], ["1", "2"])
        self.assertEqual(result["unprocessed_ids"], [])
        self.assertEqual(result["errors"], [])
        self.assertTrue(any("делю на 1 и 1" in d for d in result["diagnostics"]))

    def test_single_failure_keeps_successes_and_unprocessed(self):
        records = self._records(3)
        calls = []

        def fake_chat(messages, timeout):
            user = messages[1]["content"]
            ids = [r["id"] for r in records if f'"id":"{r["id"]}"' in user]
            calls.append(ids)
            if "1" in ids:
                return {"content": '{"recommendations": [',
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                        "finish_reason": "length"}
            return {"content": self._recs_json([ids[0]]),
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                    "finish_reason": "stop"}

        cfg = self._cfg(batch_size=2, json_retries=1)
        result = ai.analyze_vacancies(records, {"title": "x"}, "K", cfg, chat_fn=fake_chat)
        self.assertEqual(calls, [["1", "2"], ["1", "2"], ["1"], ["1"], ["2"], ["3"]])
        self.assertEqual(result["analyzed"], 2)
        self.assertEqual(result["analyzed_ids"], ["2", "3"])
        self.assertEqual(result["unprocessed_ids"], ["1"])
        self.assertEqual([r["vacancy_id"] for r in result["recommendations"]], ["2", "3"])
        self.assertEqual(len(result["errors"]), 1)
        self.assertIn("вакансия 1", result["errors"][0])
        self.assertIn("finish_reason=length", result["errors"][0])

    def test_batches_and_order(self):
        records = self._records(3)
        calls = []

        def fake_chat(messages, timeout):
            calls.append(messages)
            user = messages[1]["content"]
            batch_ids = [r["id"] for r in records if f'"id":"{r["id"]}"' in user]
            first = batch_ids[0]
            return {"content": json.dumps({"recommendations": [{
                "vacancy_id": first, "category": "recommend", "why_fit": "Хорошо",
                "gaps": "—", "risks": "—", "questions": [], "cover_letter": "Письмо"
            }]}, ensure_ascii=False),
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5}}

        cfg = self._cfg(batch_size=2)
        resume = {"title": "Python-разработчик", "about": "", "experience": [],
                  "education": [], "skills": []}
        with tempfile.TemporaryDirectory() as td:
            tracker = ai.UsageTracker(Path(td) / "usage.json", persist=False)
            result = ai.analyze_vacancies(records, resume, "КРИТЕРИИ", cfg,
                                          chat_fn=fake_chat, usage=tracker, nonce="n1")
        self.assertEqual(len(calls), 2)
        self.assertEqual(result["analyzed"], 3)
        self.assertEqual(result["batches_done"], 2)
        self.assertEqual([r["vacancy_id"] for r in result["recommendations"]], ["1", "3"])
        self.assertEqual(result["errors"], [])
        self.assertEqual(tracker.month_totals()["total_tokens"], 30)
        batch1 = calls[0][1]["content"].split("<vacancies-n1>")[1].split("</vacancies-n1>")[0]
        batch2 = calls[1][1]["content"].split("<vacancies-n1>")[1].split("</vacancies-n1>")[0]
        self.assertIn('"id":"1"', batch1)
        self.assertIn('"id":"2"', batch1)
        self.assertNotIn('"id":"3"', batch1)
        self.assertIn('"id":"3"', batch2)

    def test_run_token_limit_stops_next_batch(self):
        records = self._records(4)
        calls = []

        def fake_chat(messages, timeout):
            calls.append(messages)
            return {"content": json.dumps({"recommendations": []}),
                    "usage": {"prompt_tokens": 99000, "completion_tokens": 900}}

        cfg = self._cfg(batch_size=2, run_token_limit=100000)
        resume = {"title": "x"}
        with tempfile.TemporaryDirectory() as td:
            result = ai.analyze_vacancies(
                records, resume, "K", cfg, chat_fn=fake_chat,
                usage=ai.UsageTracker(Path(td) / "u.json", persist=False))
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["analyzed"], 2)
        self.assertTrue(any("запрос не отправлен" in n and "лимит токенов на прогон" in n
                            for n in result["notes"]))
        self.assertEqual(result["recommendations"], [])
        self.assertEqual(result["usage"]["total_tokens"], 99900)

    def test_precheck_projected_cost_blocks_before_request(self):
        records = self._records(2)
        calls = []

        def fake_chat(messages, timeout):
            calls.append(messages)
            return {"content": '{"recommendations": []}',
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1}}

        cfg = self._cfg(batch_size=2, run_cost_limit=0.000001)
        with tempfile.TemporaryDirectory() as td:
            result = ai.analyze_vacancies(
                records, {"title": "x"}, "K", cfg, chat_fn=fake_chat,
                usage=ai.UsageTracker(Path(td) / "u.json", persist=False))
        self.assertEqual(calls, [])
        self.assertEqual(result["analyzed"], 0)
        self.assertTrue(any("запрос не отправлен" in n and "прогноз стоимости" in n
                            for n in result["notes"]))
        self.assertEqual(result["usage"]["requests"], 0)

    def test_missing_usage_counted_conservatively_and_stops(self):
        records = self._records(4)
        calls = []

        def fake_chat(messages, timeout):
            calls.append(messages)
            return {"content": '{"recommendations": []}'}  # usage отсутствует

        cfg = self._cfg(batch_size=2, max_output_tokens=1000, run_token_limit=5000)
        with tempfile.TemporaryDirectory() as td:
            tracker = ai.UsageTracker(Path(td) / "u.json", persist=False)
            result = ai.analyze_vacancies(
                records, {"title": "x"}, "K", cfg, chat_fn=fake_chat, usage=tracker)
            month = tracker.month_totals()
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["analyzed"], 2)
        self.assertEqual(result["usage"]["estimated_usage_calls"], 1)
        self.assertGreater(result["usage"]["input_tokens"], 0)
        self.assertEqual(result["usage"]["output_tokens"], 1000)
        self.assertGreater(result["usage"]["estimated_cost_usd"], 0)
        self.assertEqual(month["calls"], 1)
        self.assertEqual(month["estimated_usage_calls"], 1)
        self.assertGreater(month["estimated_cost_usd"], 0)
        self.assertTrue(any("не вернул usage" in d for d in result["diagnostics"]))
        self.assertTrue(any("запрос не отправлен" in n for n in result["notes"]))

    def test_actual_usage_and_estimated_cost(self):
        records = self._records(1)
        def fake_chat(messages, timeout):
            return {"content": '{"recommendations": []}',
                    "usage": {"prompt_tokens": 100, "completion_tokens": 50}}
        cfg = self._cfg(price_input_per_mtok=0.15, price_output_per_mtok=0.50)
        with tempfile.TemporaryDirectory() as td:
            tracker = ai.UsageTracker(Path(td) / "u.json", persist=False)
            result = ai.analyze_vacancies(
                records, {"title": "x"}, "K", cfg, chat_fn=fake_chat, usage=tracker)
            month = tracker.month_totals()
        self.assertEqual(result["usage"]["input_tokens"], 100)
        self.assertEqual(result["usage"]["output_tokens"], 50)
        expected = (100 * 0.15 + 50 * 0.50) / 1_000_000
        self.assertAlmostEqual(result["usage"]["estimated_cost_usd"], expected)
        self.assertAlmostEqual(month["estimated_cost_usd"], expected)
        self.assertEqual(month["estimated_usage_calls"], 0)

    def test_validation_diagnostics_collected_and_valid_kept(self):
        records = self._records(2)
        def fake_chat(messages, timeout):
            return {"content": json.dumps({"recommendations": [
                {"vacancy_id": "1", "category": "recommend", "why_fit": "Подходит",
                 "gaps": "—", "risks": "—", "questions": [], "cover_letter": "Письмо"},
                {"vacancy_id": "2", "category": "unknown", "why_fit": "Нельзя"},
            ]}, ensure_ascii=False),
                "usage": {"prompt_tokens": 10, "completion_tokens": 5}}
        result = ai.analyze_vacancies(records, {"title": "x"}, "K", self._cfg(),
                                      chat_fn=fake_chat)
        self.assertEqual([r["vacancy_id"] for r in result["recommendations"]], ["1"])
        self.assertEqual(result["errors"], [])
        self.assertTrue(any("недопустимая/отсутствующая категория" in d
                            for d in result["diagnostics"]))
        section = ai.render_section(result, self._cfg())
        self.assertIn("Диагностика:", section)
        self.assertIn("Почему подходит:** Подходит", section)

    def test_model_error_is_captured(self):
        records = self._records(2)
        calls = []

        def fake_chat(messages, timeout):
            calls.append(messages)
            raise ai.AIError("LLM API недоступен или тайм-аут: timed out")

        result = ai.analyze_vacancies(records, {"title": "x"}, "K", self._cfg(),
                                      chat_fn=fake_chat)
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["analyzed"], 0)
        self.assertEqual(len(result["errors"]), 1)
        self.assertIn("тайм-аут", result["errors"][0])

    def test_max_vacancies(self):
        records = self._records(4)
        cfg = self._cfg(max_vacancies=2, batch_size=5)
        result = ai.analyze_vacancies(records, {"title": "x"}, "K", cfg,
                                      chat_fn=lambda m, t: {"content": '{"recommendations": []}'})
        self.assertEqual(result["considered"], 2)
        self.assertEqual(result["total"], 4)
        self.assertEqual(result["analyzed"], 2)
        self.assertTrue(any("MAX_VACANCIES" in n for n in result["notes"]))


class RenderTests(unittest.TestCase):
    def _base_result(self):
        records = ai.records_from_report_md(REPORT_MD)
        return {
            "provider": "opencode-go", "model": "glm-5.3-flash",
            "total": 2, "considered": 2, "analyzed": 2,
            "batches_total": 1, "batches_done": 1,
            "vacancies": {r["id"]: r for r in records},
            "errors": [], "notes": [],
            "recommendations": [
                {"vacancy_id": "990000001", "category": "recommend",
                 "why_fit": "AI-native и Python", "gaps": "Нет коммерческого опыта",
                 "risks": "Один разработчик?", "questions": ["Какая команда?"],
                 "cover_letter": "Здравствуйте! Хочу обсудить вакансию."},
                {"vacancy_id": "990000002", "category": "clarify",
                 "why_fit": "Автоматизация", "gaps": "—", "risks": "Нужны уточнения",
                 "questions": ["Формат работы?"], "cover_letter": "Добрый день!"},
            ],
        }

    def test_render_with_recommend_and_clarify(self):
        result = self._base_result()
        text = ai.render_section(result, make_config())
        self.assertIn("## Рекомендации ИИ", text)
        self.assertIn("opencode-go / glm-5.3-flash", text)
        self.assertIn("Проанализировано вакансий:** 2 из 2", text)
        self.assertIn("### Рекомендовано", text)
        self.assertIn("### Требуют уточнения условий и характера работы", text)
        self.assertIn("Full-stack Engineer (AI-Native / Vibe Coding) — ООО Пример", text)
        self.assertIn("https://hh.ru/vacancy/990000001", text)
        self.assertIn("Зарплата:** Не указана", text)
        self.assertIn("Формат:** Удалённо", text)
        self.assertIn("Почему подходит:** AI-native и Python", text)
        self.assertIn("Недостающие компетенции:** Нет коммерческого опыта", text)
        self.assertIn("Риски:** Один разработчик?", text)
        self.assertIn("Вопросы работодателю:**\n  - Какая команда?", text)
        self.assertIn("Сопроводительное письмо:**\n\nЗдравствуйте! Хочу обсудить вакансию.", text)

    def test_render_empty_and_error(self):
        cfg = make_config()
        none = {"total": 2, "analyzed": 2, "errors": [], "notes": [],
                "vacancies": {}, "recommendations": []}
        text = ai.render_section(none, cfg)
        self.assertIn("Подходящих вакансий не найдено.", text)
        empty = ai.render_section({"total": 0}, cfg)
        self.assertIn("Новых вакансий для ИИ-анализа", empty)
        failed = {"total": 2, "analyzed": 0, "errors": ["HTTP 401"], "notes": [],
                  "vacancies": {}, "recommendations": []}
        text = ai.render_section(failed, cfg)
        self.assertIn("Ошибка ИИ-анализа", text)
        self.assertIn("HTTP 401", text)
        self.assertIn("ИИ-анализ не выполнен", text)
        err = ai.error_section("резюме не найдено", cfg)
        self.assertIn("ИИ-анализ недоступен", err)
        self.assertIn("opencode-go / glm-5.3-flash", err)

    def test_render_marks_applied_without_reoffering(self):
        result = self._base_result()
        text = ai.render_section(result, make_config(),
                                 applied_ids={"990000001"})
        self.assertIn("## Рекомендации ИИ", text)
        self.assertIn("### Отклик уже отправлен", text)
        self.assertNotIn("AI-native и Python", text)
        self.assertNotIn("Здравствуйте! Хочу обсудить вакансию.", text)
        self.assertIn("Автоматизация", text)
        self.assertIn("Добрый день!", text)
        applied_block = text.split("### Отклик уже отправлен", 1)[1]
        self.assertIn("https://hh.ru/vacancy/990000001", applied_block)
        self.assertIn("отклик уже отправлен", applied_block)
        self.assertNotIn("990000002", applied_block)

    def test_render_all_applied_has_no_empty_message(self):
        result = self._base_result()
        text = ai.render_section(result, make_config(),
                                 applied_ids={"990000001", "990000002"})
        self.assertNotIn("Подходящих вакансий не найдено", text)
        self.assertNotIn("Хочу обсудить вакансию", text)
        self.assertNotIn("Добрый день!", text)
        self.assertIn("Новых активных рекомендаций нет", text)
        self.assertIn("### Отклик уже отправлен", text)
        applied_block = text.split("### Отклик уже отправлен", 1)[1]
        self.assertIn("https://hh.ru/vacancy/990000001", applied_block)
        self.assertIn("https://hh.ru/vacancy/990000002", applied_block)


class AppendAndConfigTests(unittest.TestCase):
    def test_disabled_returns_unchanged(self):
        cfg = make_config(enabled=False)
        report = "# Отчёт\n\nтекст\n"
        self.assertEqual(ai.append_to_report(report, [{"id": "1"}], config=cfg), report)

    def test_no_vacancies_appends_static_without_hh(self):
        cfg = make_config(enabled=True, preferences_path="/no/such/file")
        with mock.patch.object(hr, "fetch_resume_profile",
                               side_effect=AssertionError("HH не должен вызываться")):
            out = ai.append_to_report("# Отчёт\n", [], config=cfg)
        self.assertIn("## Рекомендации ИИ", out)
        self.assertIn("Новых вакансий для ИИ-анализа", out)
        self.assertTrue(out.startswith("# Отчёт\n"))

    def test_errors_keep_main_report(self):
        cfg = make_config(enabled=True, preferences_path="/no/such/file.md")
        out = ai.append_to_report("# Отчёт\n\nСтрока\n", [{"id": "1"}], config=cfg,
                                  resume={"title": "Python"})
        self.assertIn("# Отчёт\n\nСтрока", out)
        self.assertIn("ИИ-анализ недоступен", out)
        self.assertIn("Не удалось прочитать критерии", out)

    def test_resume_skip_reason_prevents_hh_and_llm(self):
        cfg = make_config(enabled=True)
        with mock.patch.object(hr, "fetch_resume_profile",
                               side_effect=AssertionError("HH не должен вызываться")), \
                mock.patch.object(ai, "analyze_vacancies",
                                  side_effect=AssertionError("LLM не должен вызываться")):
            out = ai.append_to_report(
                "# Отчёт\n\n", [{"id": "1"}], config=cfg,
                resume_skip_reason="доступ к hh.ru ограничен (HTTP 429); запрос резюме не выполнялся")
        self.assertTrue(out.startswith("# Отчёт\n"))
        self.assertIn("ИИ-анализ пропущен", out)
        self.assertIn("HTTP 429", out)
        self.assertNotIn("ИИ-анализ недоступен", out)

    def test_resume_blocked_during_fetch_skips_without_llm(self):
        with tempfile.TemporaryDirectory() as td:
            prefs = Path(td) / "prefs.md"
            prefs.write_text("КРИТЕРИИ", encoding="utf-8")
            cfg = make_config(enabled=True, preferences_path=str(prefs))
            callback_events = []
            with mock.patch.object(hr, "fetch_resume_profile",
                                   side_effect=hr.ResumeBlocked("доступ к hh.ru ограничен",
                                                                retry_after=30)), \
                    mock.patch.object(ai, "analyze_vacancies",
                                      side_effect=AssertionError("LLM не должен вызываться")):
                out = ai.append_to_report(
                    "# Отчёт\n\n", [{"id": "1"}], config=cfg,
                    resume_block_callback=callback_events.append)
        self.assertIn("ИИ-анализ пропущен", out)
        self.assertIn("доступ к hh.ru ограничен", out)
        self.assertEqual(len(callback_events), 1)
        self.assertEqual(callback_events[0].retry_after, 30)

    def test_append_with_fake_model(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            prefs = tmp / "prefs.md"
            prefs.write_text("КРИТЕРИИ-КАНДИДАТА", encoding="utf-8")
            cfg = make_config(enabled=True, preferences_path=str(prefs),
                              usage_path=str(tmp / "should-not-be-written.json"))
            resume = {"title": "Python-разработчик", "about": "Опыт", "skills": ["Python"],
                      "email": "must-not-be-sent@example.com"}
            vacancy = {"id": "990000001",
                       "name": "Full-stack Engineer (AI-Native / Vibe Coding)",
                       "employer": {"name": "ООО Пример"},
                       "alternate_url": "https://hh.ru/vacancy/990000001",
                       "area": {"name": "Москва"}, "salary": None,
                       "work_format": [{"name": "Удалённо"}],
                       "experience": {"name": "Нет опыта"},
                       "employment_form": {"name": "Полная занятость"},
                       "work_schedule_by_days": [{"name": "5/2"}],
                       "published_at": "2026-12-17", "key_skills": [{"name": "Python"}],
                       "description": "<p>Полное описание обязанностей</p>"}
            seen_messages = []

            def fake_chat(messages, timeout):
                seen_messages.append(messages)
                return {"content": json.dumps({"recommendations": [{
                    "vacancy_id": "990000001", "category": "recommend",
                    "why_fit": "Python и AI", "gaps": "—", "risks": "—",
                    "questions": ["Команда?"], "cover_letter": "Здравствуйте!"}]},
                    ensure_ascii=False),
                    "usage": {"prompt_tokens": 100, "completion_tokens": 50}}

            out = ai.append_to_report("# HH Daily\n\n",
                                      [vacancy], config=cfg, resume=resume,
                                      chat_fn=fake_chat, persist_usage=False)
            self.assertFalse((tmp / "should-not-be-written.json").exists())
        self.assertIn("## Рекомендации ИИ", out)
        self.assertIn("Full-stack Engineer (AI-Native / Vibe Coding) — ООО Пример", out)
        self.assertIn("Здравствуйте!", out)
        user_prompt = seen_messages[0][1]["content"]
        self.assertIn("КРИТЕРИИ-КАНДИДАТА", user_prompt)
        self.assertIn("Полное описание обязанностей", user_prompt)
        self.assertNotIn("must-not-be-sent@example.com", user_prompt)

    def test_analyze_report_part_marks_unprocessed_on_skip(self):
        cfg = make_config(enabled=True)
        part = ai.analyze_report_part(
            [{"id": "1"}, {"id": "2"}], config=cfg,
            resume_skip_reason="нет сессии")
        self.assertEqual(part["status"], "skipped")
        self.assertEqual(part["unprocessed_ids"], ["1", "2"])
        self.assertEqual(part["analyzed_ids"], [])

    def test_config_from_env_and_key_file(self):
        with tempfile.TemporaryDirectory() as td:
            key_file = Path(td) / "key"
            key_file.write_text("secret-key\n", encoding="utf-8")
            env = {
                "HH_AI_ENABLED": "true", "HH_AI_PROVIDER": "opencode-go",
                "HH_AI_MODEL": "glm-5.3-flash", "HH_AI_API_KEY_FILE": str(key_file),
                "HH_AI_TIMEOUT_SECONDS": "45", "HH_AI_BATCH_SIZE": "3",
                "HH_AI_RUN_TOKEN_LIMIT": "150000",
                "HH_AI_MONTH_COST_LIMIT": "1.5",
                "HH_AI_PRICE_INPUT_PER_MTOK": "0.15",
                "HH_AI_PRICE_OUTPUT_PER_MTOK": "0.5",
                "HH_AI_EST_CHARS_PER_TOKEN": "2.5",
                "HH_AI_MAX_OUTPUT_TOKENS": "7000",
                "HH_AI_STRUCTURED_OUTPUT": "json_object",
                "HH_AI_JSON_RETRIES": "2",
            }
            with mock.patch.dict(os.environ, env, clear=False):
                cfg = ai.AIConfig.from_env()
            self.assertTrue(cfg.enabled)
            self.assertEqual(cfg.timeout, 45.0)
            self.assertEqual(cfg.batch_size, 3)
            self.assertEqual(cfg.run_token_limit, 150000)
            self.assertEqual(cfg.month_cost_limit, 1.5)
            self.assertEqual(cfg.est_chars_per_token, 2.5)
            self.assertEqual(cfg.max_output_tokens, 7000)
            self.assertEqual(cfg.structured_output, "json_object")
            self.assertEqual(cfg.json_retries, 2)
            self.assertEqual(cfg.get_api_key(), "secret-key")
            self.assertNotIn("secret-key", repr(cfg))

    def test_config_bad_number(self):
        with mock.patch.dict(os.environ, {"HH_AI_BATCH_SIZE": "abc"}, clear=False):
            with self.assertRaises(ai.AIConfigError):
                ai.AIConfig.from_env()


class CallLLMTests(unittest.TestCase):
    def test_call_llm_request_and_response(self):
        captured = {}

        class FakeResponse:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return json.dumps({"model": "glm-5.3-flash", "choices": [
                    {"message": {"content": "ok"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 2}}).encode()

        def fake_urlopen(request, timeout=None):
            captured["url"] = request.full_url
            captured["headers"] = dict(request.header_items())
            captured["body"] = json.loads(request.data.decode())
            captured["timeout"] = timeout
            return FakeResponse()

        cfg = make_config(api_key="k-secret")
        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            result = ai.call_llm([{"role": "user", "content": "привет"}], cfg, 33)
        self.assertEqual(result["content"], "ok")
        self.assertEqual(result["finish_reason"], "stop")
        self.assertEqual(captured["url"], ai.DEFAULT_BASE_URL + "/chat/completions")
        headers = {k.lower(): v for k, v in captured["headers"].items()}
        self.assertEqual(headers["authorization"], "Bearer k-secret")
        self.assertIn("x-opencode-session", headers)
        self.assertIn("user-agent", headers)
        self.assertEqual(captured["body"]["model"], "glm-5.3-flash")
        self.assertEqual(captured["body"]["max_tokens"], 1000)
        self.assertEqual(captured["body"]["response_format"],
                         ai.RESPONSE_JSON_SCHEMA)
        self.assertEqual(captured["timeout"], 33)

    def test_call_llm_response_format_fallback_on_400(self):
        calls = []

        class FakeResponse:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return json.dumps({"choices": [
                    {"message": {"content": "ok"}, "finish_reason": "stop"}]}).encode()

        def fake_urlopen(request, timeout=None):
            body = json.loads(request.data.decode())
            calls.append(body)
            if len(calls) == 1:
                raise urllib.error.HTTPError("http://x", 400, "Bad Request", {}, io.BytesIO(b""))
            return FakeResponse()

        cfg = make_config()
        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            result = ai.call_llm([{"role": "user", "content": "x"}], cfg, 10)
        self.assertEqual(len(calls), 2)
        self.assertIn("response_format", calls[0])
        self.assertNotIn("response_format", calls[1])
        self.assertEqual(result["content"], "ok")

    def test_call_llm_http_error_no_raw_body(self):
        err = urllib.error.HTTPError(
            "http://x", 429, "Too Many", {"Retry-After": "30"},
            io.BytesIO(b'{"error":"secret@example.com rate limit"}'))
        with mock.patch("urllib.request.urlopen", side_effect=err):
            with self.assertRaises(ai.AIError) as ctx:
                ai.call_llm([{"role": "user", "content": "x"}], make_config(), 10)
        message = str(ctx.exception)
        self.assertIn("HTTP 429", message)
        self.assertIn("Retry-After: 30", message)
        self.assertNotIn("secret@example.com", message)
        self.assertNotIn("rate limit", message)


class CliOfflineTests(unittest.TestCase):
    def test_cli_offline_uses_resume_json_and_no_hh(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            report = root / "report.md"
            report.write_text(REPORT_MD, encoding="utf-8")
            resume = root / "resume.json"
            resume.write_text(json.dumps({
                "title": "Python-разработчик", "about": "Опыт",
                "skills": ["Python"], "email": "hidden@example.com"}),
                encoding="utf-8")
            prefs = root / "prefs.md"
            prefs.write_text("КРИТЕРИИ", encoding="utf-8")
            out = root / "out.md"
            usage = root / "usage.json"
            with mock.patch.object(hr, "fetch_resume_profile",
                                   side_effect=AssertionError("HH не должен вызываться")), \
                 mock.patch.object(ai, "call_llm", return_value={
                     "content": json.dumps({"recommendations": [{
                         "vacancy_id": "990000001", "category": "recommend",
                         "why_fit": "Подходит", "gaps": "—", "risks": "—",
                         "questions": [], "cover_letter": "Письмо"}]},
                         ensure_ascii=False),
                     "usage": {"prompt_tokens": 10, "completion_tokens": 5}}) as m:
                with redirect_stdout(io.StringIO()):
                    code = ai.main([
                        "--report", str(report), "--out", str(out),
                        "--resume-json", str(resume), "--offline",
                        "--preferences", str(prefs),
                        "--usage-path", str(usage),
                        "--api-key-file", str(root / "no-key-needed-with-mock"),
                        "--model", "glm-5.3-flash"])
            self.assertEqual(code, 0)
            self.assertEqual(m.call_count, 1)
            text = out.read_text(encoding="utf-8")
            self.assertIn("## Рекомендации ИИ", text)
            self.assertIn("990000001", text)
            self.assertIn("Полное описание вакансии", REPORT_MD)
            prompt = m.call_args[0][0][1]["content"]
            self.assertNotIn("hidden@example.com", prompt)
            saved = json.loads(usage.read_text(encoding="utf-8"))
            month = next(iter(saved["months"].values()))
            self.assertEqual(month["calls"], 1)
            self.assertEqual(month["total_tokens"], 15)
            self.assertGreaterEqual(month["estimated_cost_usd"], 0)

    def test_cli_offline_unavailable_api_keeps_report(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            report = root / "report.md"
            report.write_text(REPORT_MD, encoding="utf-8")
            resume = root / "resume.json"
            resume.write_text(json.dumps({"title": "Python-разработчик",
                                          "about": "Опыт", "skills": ["Python"]}),
                              encoding="utf-8")
            prefs = root / "prefs.md"
            prefs.write_text("КРИТЕРИИ", encoding="utf-8")
            out = root / "out.md"
            usage = root / "usage.json"
            with mock.patch.object(ai, "call_llm",
                                   side_effect=ai.AIError("LLM API вернул HTTP 503")):
                with redirect_stdout(io.StringIO()):
                    code = ai.main([
                        "--report", str(report), "--out", str(out),
                        "--resume-json", str(resume), "--offline",
                        "--preferences", str(prefs), "--usage-path", str(usage)])
            self.assertEqual(code, 0)
            text = out.read_text(encoding="utf-8")
            self.assertTrue(text.startswith(REPORT_MD.rstrip()))
            self.assertIn("Ошибка ИИ-анализа", text)
            self.assertIn("HTTP 503", text)
            self.assertFalse(usage.exists())

    def test_cli_offline_requires_resume(self):
        with tempfile.TemporaryDirectory() as td:
            report = Path(td) / "r.md"
            report.write_text(REPORT_MD, encoding="utf-8")
            err = io.StringIO()
            with mock.patch.object(sys, "stderr", err):
                code = ai.main(["--report", str(report), "--offline"])
            self.assertEqual(code, 2)
            self.assertIn("--offline требует --resume-json", err.getvalue())


if __name__ == "__main__":
    unittest.main()
