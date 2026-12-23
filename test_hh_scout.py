#!/usr/bin/env python3
"""Локальные офлайн-тесты разбора страниц hh.ru и логики отчёта.

Сеть не используется: страницы подменяются минимальными HTML-заглушками
с тем же <template id="HH-Lux-InitialState">, что и на реальном hh.ru.
"""
import contextlib
import io
import json
import tempfile
import unittest
from argparse import Namespace
from html import escape
from pathlib import Path

import hh_scout as h


def page_with_state(state):
    body = escape(json.dumps(state, ensure_ascii=False))
    return ('<html><body><template style="display:none" id="HH-Lux-InitialState">'
            + body + '</template></body></html>')


def raw_vacancy(vid="123", **over):
    value = {
        "vacancyId": int(vid),
        "name": "Инженер автоматизации",
        "company": {"name": "ООО Ромашка", "category": "COMPANY"},
        "compensation": {"from": 80000, "to": 100000, "currencyCode": "RUR",
                         "gross": True, "mode": "MONTH",
                         "frequency": "TWICE_PER_MONTH"},
        "workFormats": ["REMOTE", "HYBRID"],
        "workExperience": "between1And3",
        "employmentForm": "FULL",
        "workScheduleByDays": ["FIVE_ON_TWO_OFF"],
        "area": {"name": "Москва"},
        "address": {"displayName": "Москва, ул. Тестовая, 1"},
        "publicationTimeIso": "2026-12-15T10:00:00+03:00",
        "keySkills": ["Python", "Linux"],
        "description": "<p>Обязанности:</p><ul><li>Автоматизация обменов</li></ul>",
    }
    value.update(over)
    return value


def raw_list_item(vid, name="Инженер автоматизации", area="Москва",
                  formats=("REMOTE",), address="Москва, ул. Тестовая, 1",
                  published=None):
    item = {
        "vacancyId": int(vid),
        "name": name,
        "company": {"name": "ООО Ромашка", "@category": "COMPANY"},
        "area": {"name": area},
        "workFormats": [{"workFormatsElement": list(formats)}],
        "address": {"displayName": address},
    }
    if published is not None:
        item["publicationTime"] = {"@timestamp": int(published), "$": ""}
    return item


class FakeSite:
    def __init__(self, pages=None, vacancies=None, search_items=None):
        self.pages = pages or {}
        self.vacancies = vacancies or {}
        self.search_items = search_items

    def search_page(self, query, area, remote_only, page=0, search_field="name"):
        if self.search_items is not None:
            return self.search_items, {}
        return [raw_list_item("1"), raw_list_item("2"),
                raw_list_item("1"), raw_list_item("3")], {}

    def vacancy(self, vid):
        if vid in self.vacancies:
            return self.vacancies[vid]
        return h.site_vacancy(raw_vacancy(vid))


class SiteParsingTests(unittest.TestCase):
    def test_state_and_search_page(self):
        state = {"vacancySearchResult": {
            "vacancies": [{"vacancyId": 111, "name": "A"},
                          {"vacancyId": "bad", "name": "B"}],
            "paging": {"lastPage": {"page": 0}},
        }}
        site = h.Site()
        site.fetch = lambda url: page_with_state(state)
        items, paging = site.search_page("python", "1", True, 0)
        self.assertEqual(len(items), 2)
        self.assertEqual(paging["lastPage"]["page"], 0)
        self.assertEqual(list(site.search("python", "1", True)),
                         [{"id": "111", "name": "A"}])

    def test_site_search_priority_freshness_remote(self):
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
        site = FakeSite(search_items=items)
        args = Namespace(query=["q"], area="113", remote_only=False)
        ordered = [item["id"] for item in h.site_search(site, args)]
        # группа 1: AI-разработчик (150) свежее Full-stack Engineer (100);
        # группа 2: удалённая из Новосибирска (300) выше московской (200) по свежести;
        # стажировка (400) — в самом конце очереди.
        self.assertEqual(ordered, ["105", "103", "101", "102", "104"])

    def test_captcha_page_is_reported(self):
        site = h.Site()
        site.fetch = lambda url: "<html><body>Please confirm captcha</body></html>"
        with self.assertRaises(h.ScoutError) as ctx:
            site.search_page("python", "1", False, 0)
        self.assertIn("CAPTCHA", str(ctx.exception))

    def test_vacancy_normalization(self):
        site = h.Site()
        state = {"vacancyView": {"vacancyFull": {"vacancy": raw_vacancy("777")}}}
        site.fetch = lambda url: page_with_state(state)
        v = site.vacancy("777")
        self.assertEqual(v["id"], "777")
        self.assertEqual(v["employer"]["name"], "ООО Ромашка")
        self.assertEqual(h.salary_string(v),
                         "80 000–100 000 RUR (до налогов) за месяц два раза в месяц")
        self.assertEqual(h.work_format(v), "Удалённо, Гибрид")
        self.assertEqual(h.name(v["experience"]), "От 1 года до 3 лет")
        self.assertEqual(h.name(v["employment_form"]), "Полная занятость")
        self.assertEqual(h.name(v["work_schedule_by_days"]), "5/2")
        self.assertEqual(h.name(v["key_skills"]), "Python, Linux")
        text = h.vacancy_section(v, 1)
        self.assertIn("Автоматизация обменов", text)
        self.assertIn("https://hh.ru/vacancy/777", text)

    def test_no_salary_is_not_hidden(self):
        v = h.site_vacancy(raw_vacancy("5", compensation={"noCompensation": {}}))
        self.assertEqual(h.salary_string(v), "Не указана")
        self.assertIn("Зарплата: Не указана", h.vacancy_section(v, 1))

    def test_ai_agent_query_groups(self):
        self.assertIn("vibe coding", h.TITLE_QUERIES)
        self.assertIn("AI-разработчик", h.TITLE_QUERIES)
        lowercase_titles = [q.lower() for q in h.TITLE_QUERIES]
        self.assertEqual(lowercase_titles.count("разработчик внутренних инструментов"), 1)
        for query in ("vibe coding разработчик", "vibe coding Python",
                      "вайб кодинг разработчик", "AI-assisted development",
                      "AI-first", "AI-native", "ИИ-агенты разработка",
                      "Codex Python", "Claude Code", "Cursor Python"):
            self.assertIn(query, h.AI_AGENT_FULLTEXT_QUERIES)
            self.assertIn(query, h.DEFAULT_QUERIES)
            self.assertEqual(h.query_search_field(query), "")
        for query in ("vibe coding", "vibe coder", "вайб кодер", "вайбкодер",
                      "AI-разработчик"):
            self.assertEqual(h.query_search_field(query), "name")
        self.assertEqual(h.query_search_field("Python-разработчик"), "name")
        self.assertEqual(h.query_search_field("разработчик измерительных приборов"), "")

    def test_agency_hint(self):
        v = h.site_vacancy(raw_vacancy("6", company={"name": "Агентство",
                                                      "category": "AGENCY"}))
        flags = h.signals(v, h.clean(v["description"]))
        self.assertTrue(any("AGENCY" in flag for flag in flags))

    def test_prefilters(self):
        self.assertTrue(h.title_blocked("Директор категории Пиво и табак"))
        self.assertTrue(h.title_blocked("Инженер технической поддержки (1 линия)"))
        self.assertTrue(h.title_blocked("Инженер технической поддержки (2 линия)"))
        self.assertTrue(h.title_blocked("Ручное тестирование"))
        self.assertTrue(h.title_blocked("Тестировщик ПО"))
        self.assertFalse(h.title_blocked("Инженер по автоматизации"))
        self.assertFalse(h.title_blocked("Разработчик систем автоматизации логистики"))
        self.assertFalse(h.title_blocked("Тестировщик-автоматизатор"))  # не ручное тестирование
        # новая стратегия: разработка ПО, а не внедрение у заказчиков
        self.assertFalse(h.title_blocked("Инженер по внедрению ИИ в бизнес-процессы"))
        self.assertFalse(h.title_blocked("Инженер по разработке и внедрению ИИ-решений"))
        self.assertFalse(h.title_blocked("Инженер по автоматизации внутренних бизнес-процессов"))
        self.assertFalse(h.title_blocked("Разработчик по сопровождению ПО"))
        self.assertTrue(h.title_blocked("Инженер по внедрению SIEM"))
        self.assertTrue(h.title_blocked("Инженер по внедрению и сопровождению ПО"))
        self.assertTrue(h.title_blocked("Инженер по сопровождению ПО"))
        self.assertTrue(h.title_blocked("Стажер (IT поддержка)"))
        self.assertFalse(h.title_blocked("Разработчик систем поддержки"))
        self.assertTrue(h.title_blocked("Системный администратор Linux"))
        self.assertTrue(h.title_blocked("Presales Engineer"))
        self.assertTrue(h.title_blocked("Пусконаладчик"))
        self.assertTrue(h.title_blocked("Менеджер по внедрению"))
        self.assertTrue(h.title_blocked("Единственный разработчик"))
        # другой основной язык — мимо; Python/ИИ/интеграции в названии — оставляем
        self.assertTrue(h.title_blocked("Java разработчик (стажер)"))
        self.assertTrue(h.title_blocked("JavaScript/React разработчик (стажер)"))
        self.assertTrue(h.title_blocked("Программист-стажер 1С"))
        self.assertTrue(h.title_blocked("Программист 1С (Комплексная автоматизация)"))
        self.assertTrue(h.title_blocked("Программист 1С в команду автоматизации"))
        self.assertTrue(h.title_blocked("Инженер-программист .Net"))
        self.assertTrue(h.title_blocked("Разработчик VBA / Excel"))
        self.assertTrue(h.title_blocked(
            "Инженер-разработчик серийных радиоустройств (С++17/20, STM32)"))
        self.assertTrue(h.title_blocked("Rust-разработчик (интеграция OpenFGA)"))
        self.assertFalse(h.title_blocked("Backend-разработчик (Python, Frappe)"))
        self.assertFalse(h.title_blocked("Разработчик интеграций (Python/Go)"))
        self.assertFalse(h.title_blocked("Стажёр-разработчик"))
        # приборы / научное оборудование / АПК — приоритетное направление, язык не блокирует
        self.assertFalse(h.title_blocked("Инженер-программист измерительных приборов (C++)"))
        self.assertFalse(h.title_blocked("Разработчик научного оборудования"))
        self.assertFalse(h.title_blocked("Разработчик АПК (C#)"))

        self.assertEqual(h.role_priority("Python-разработчик (Junior)"), 0)
        self.assertEqual(h.role_priority("Junior AI/LLM Engineer"), 0)
        # стажировки/интернатуры — в самый конец, даже если это разработчик/Engineer
        self.assertEqual(h.role_priority("Стажёр-разработчик"), 5)
        self.assertEqual(h.role_priority("Стажер Forward Deploy Engineer"), 5)
        self.assertEqual(h.role_priority(
            "AI Intern Product Manager / AI Intern Product Builder (Vibe Coding)"), 5)
        # приоритетные названия
        for title in (
            "Full-stack Engineer (AI-Native / Vibe Coding)",
            "Fullstack Engineer",
            "Software Engineer",
            "AI Engineer (Fullstack, С#)",
            "AI/ML Engineer (LLM/RAG)",
            "AI-разработчик (Vibe Coder)",
            "Вайбкодер / AI - программист",
            "Vibe Coder / AI Product Developer",
            "Инженер-разработчик радиоэлектронной аппаратуры",
        ):
            self.assertEqual(h.role_priority(title), 1, title)
        # остальные разработчики и Senior/Lead
        self.assertEqual(h.role_priority("Разработчик внутренних инструментов"), 2)
        self.assertEqual(h.role_priority("Python-разработчик"), 2)
        self.assertEqual(h.role_priority("Middle Python-разработчик"), 3)
        self.assertEqual(h.role_priority("Senior Python-разработчик"), 3)
        # смежные роли; само слово «инженер» приоритет не повышает
        for title in (
            "Инженер по автоматизации бизнес-процессов",
            "Инженер-проектировщик",
            "Сервисный инженер",
            "AI Project Manager (Vibe coding)",
        ):
            self.assertEqual(h.role_priority(title), 4, title)
        # свежесть публикации из элемента выдачи
        self.assertEqual(h.site_publication_ts(
            {"publicationTime": {"@timestamp": 1797524638, "$": ""}}), 1797524638)
        self.assertGreater(
            h.site_publication_ts({"publicationTime": {"$": "2026-12-17T10:00:00+03:00"}}),
            h.site_publication_ts({"publicationTimeIso": "2026-12-16T10:00:00+03:00"}))
        self.assertEqual(h.site_publication_ts({}), 0)

        self.assertFalse(h.contains_positive("Без командировок.", h.TRIP_RE))
        self.assertTrue(h.contains_positive("Готовность к командировкам.", h.TRIP_RE))
        self.assertFalse(h.contains_positive("Дневные смены, без ночных смен.", h.NIGHT_RE))
        self.assertTrue(h.contains_positive("ночные смены", h.NIGHT_RE))
        self.assertTrue(h.contains_positive("(день 09:00–21:00 / ночь 21:00–09:00)", h.NIGHT_RE))
        self.assertTrue(h.contains_positive("ручное тестирование", h.MANUAL_TEST_RE))
        self.assertFalse(h.contains_positive("не ручное тестирование", h.MANUAL_TEST_RE))

        self.assertTrue(h.geo_allowed("Новосибирск", ["REMOTE"], ""))
        self.assertTrue(h.geo_allowed("Москва", ["HYBRID"], "Москва"))
        self.assertFalse(h.geo_allowed("Казань", ["HYBRID"], "Казань"))
        self.assertTrue(h.geo_allowed("Москва", ["ON_SITE"], "Москва, метро Тестовая"))
        self.assertTrue(h.geo_allowed("Москва", ["ON_SITE"], "Москва, метро Арбатская"))
        self.assertFalse(h.geo_allowed("Казань", ["ON_SITE"], "Казань, метро Тестовая"))
        # офис рядом с метро (<= 15 минут пешком) — подходит
        near_station = [{"name": "Тестовая", "coord": (55.64, 37.62)}]
        self.assertTrue(h.geo_allowed(
            "Москва", ["ON_SITE"], "Москва, метро Тестовая",
            coords=(55.64, 37.62), metro=near_station))
        # офис далеко от метро (~2 км пешком) — не подходит
        far_walk_station = [{"name": "Тестовая", "coord": (55.63, 37.61)}]
        self.assertFalse(h.geo_allowed(
            "Москва", ["ON_SITE"], "Москва, метро Тестовая",
            coords=(55.65, 37.61), metro=far_walk_station))
        # пешая доступность из описания (> 15 минут) — не подходит
        self.assertFalse(h.geo_allowed(
            "Москва", ["ON_SITE"], "Москва", description="До метро 25 минут пешком"))

    def test_vacancy_allowed(self):
        ok = h.site_vacancy(raw_vacancy("10", workFormats=["REMOTE"]))
        self.assertTrue(h.vacancy_allowed(ok))
        senior = h.site_vacancy(raw_vacancy("11", workExperience="moreThan6"))
        self.assertTrue(h.vacancy_allowed(senior))
        agency = h.site_vacancy(raw_vacancy("12", company={"name": "Агентство",
                                                            "category": "AGENCY"}))
        self.assertFalse(h.vacancy_allowed(agency))
        trip = h.site_vacancy(raw_vacancy("13", description="<p>Частые командировки.</p>"))
        self.assertFalse(h.vacancy_allowed(trip))
        hybrid_other_city = h.site_vacancy(raw_vacancy(
            "14", area={"name": "Казань"}, workFormats=["HYBRID"]))
        self.assertFalse(h.vacancy_allowed(hybrid_other_city))
        sole = h.site_vacancy(raw_vacancy(
            "15", description="<p>Вы станете единственным разработчиком в компании.</p>"))
        self.assertFalse(h.vacancy_allowed(sole))
        not_sole = h.site_vacancy(raw_vacancy(
            "16", description="<p>Не единственный разработчик: команда из пяти человек.</p>"))
        self.assertTrue(h.vacancy_allowed(not_sole))
        client_site = h.site_vacancy(raw_vacancy(
            "17", description="<p>Внедрение и сопровождение на объектах заказчиков.</p>"))
        self.assertFalse(h.vacancy_allowed(client_site))


class SavedPageTests(unittest.TestCase):
    def test_state_template_variant(self):
        state = {"vacancySearchResult": {"vacancies": [
            {"vacancyId": 11, "name": "Python-разработчик", "company": {"name": "ООО"}},
        ]}}
        items = h.parse_saved_html(page_with_state(state))
        self.assertEqual(items[0]["id"], "11")
        self.assertEqual(items[0]["name"], "Python-разработчик")
        self.assertEqual(items[0]["company"], "ООО")

    def test_find_resume_id_and_cookie_file(self):
        raw = ('<!-- saved from url=(0107)https://hh.ru/search/vacancy?'
               'resume=abc123&from=resumelist&hhtmFrom=profile -->')
        self.assertEqual(h.find_resume_id(raw), "abc123")
        with tempfile.TemporaryDirectory() as tmp:
            cookie_path = Path(tmp) / "cookie.txt"
            cookie_path.write_text("Cookie: sid=abc; other=1\n", encoding="utf-8")
            self.assertEqual(h.session_cookie(str(cookie_path)), "sid=abc; other=1")
            cookie_path.write_text("sid=abc; other=1\n", encoding="utf-8")
            self.assertEqual(h.session_cookie(str(cookie_path)), "sid=abc; other=1")
            curl = ("curl 'https://hh.ru/search/vacancy?resume=x' -H 'accept: text/html' "
                    "-H 'cookie: sid=abc; other=1' --compressed")
            cookie_path.write_text(curl, encoding="utf-8")
            self.assertEqual(h.session_cookie(str(cookie_path)), "sid=abc; other=1")
            curl_cmd = ('curl --url ^"https://chatik.hh.ru/x^" ^\n'
                        '  -b ^"sid=abc; other=1^" ^\n'
                        '  -H ^"user-agent: Chrome^";ub')
            cookie_path.write_text(curl_cmd, encoding="utf-8")
            self.assertEqual(h.session_cookie(str(cookie_path)), "sid=abc; other=1")
            # cmd-cURL с JSON внутри cookie и экранированной кавычкой
            curl_cmd2 = ('curl --url ^"https://hh.ru/api/fl^" ^\n'
                         '  -b ^"a=1; filters=^{^\\^"show^\\^":false^}; hhtoken=xyz^" ^\n'
                         '  -H ^"user-agent: Chrome^";ub')
            cookie_path.write_text(curl_cmd2, encoding="utf-8")
            self.assertEqual(h.session_cookie(str(cookie_path)),
                             'a=1; filters={"show":false}; hhtoken=xyz')

    def test_load_live_recommendations(self):
        state = {"vacancySearchResult": {"vacancies": [
            {"vacancyId": 77, "name": "Python-разработчик", "company": {"name": "X"}},
        ]}}
        page = ("<html><h1>Найдено 1 подходящих вакансий для резюме</h1>"
                + page_with_state(state) + "</html>")

        class LiveSite:
            base = h.SITE
            def __init__(self):
                self.calls = []
            def fetch(self, url, cookie=None):
                self.calls.append((url, cookie))
                return page

        site = LiveSite()
        items = h.load_live_recommendations(site, "sid=1; x=2", "abc123", 1)
        self.assertEqual([i["id"] for i in items], ["77"])
        self.assertIn("resume=abc123", site.calls[0][0])
        self.assertEqual(site.calls[0][1], "sid=1; x=2")

    def test_load_live_rejects_anonymous_page(self):
        state = {"vacancySearchResult": {"vacancies": [
            {"vacancyId": 78, "name": "X", "company": {"name": "Y"}},
        ]}}
        page = ("<html><h1>Найдено 821 113 вакансий</h1>"
                + page_with_state(state) + "</html>")

        class LiveSite:
            base = h.SITE
            def fetch(self, url, cookie=None):
                return page

        with self.assertRaises(h.ScoutError):
            h.load_live_recommendations(LiveSite(), "sid=1", "abc123", 1)

    def test_fetch_chat_data_pagination(self):
        class FakeChatSite:
            def __init__(self):
                self.urls = []
            def fetch_json(self, url, cookie=None):
                self.urls.append(url)
                if "lastMessageId=3" in url:
                    return {"chat": {"messages": {"items": [
                        {"id": 1, "creationTime": "2026-12-16T10:00:00+03:00"},
                        {"id": 2, "creationTime": "2026-12-16T10:01:00+03:00"},
                        {"id": 3, "creationTime": "2026-12-16T10:02:00+03:00"}],
                        "hasMore": False}}}
                return {"chat": {"messages": {"items": [
                    {"id": 3, "creationTime": "2026-12-16T10:02:00+03:00"},
                    {"id": 4, "creationTime": "2026-12-16T10:03:00+03:00"}],
                    "hasMore": True}}}
        fake = FakeChatSite()
        data = h.fetch_chat_data(fake, "cookie", 55, expected_count=4)
        ids = [m["id"] for m in data["chat"]["messages"]["items"]]
        self.assertEqual(ids, [1, 2, 3, 4])
        self.assertEqual(len(fake.urls), 2)
        self.assertIn("lastMessageId=3", fake.urls[1])

    def test_update_negotiation_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_history = h.HISTORY
            h.HISTORY = Path(tmp) / "negotiations_history.json"
            try:
                topic = {
                    "id": 1, "vacancyId": 10, "chatId": 100,
                    "creationTime": "2026-12-15T23:00:00+03:00",
                    "initialTopicType": "RESPONSE_BY_APPLICANT",
                    "lastState": "RESPONSE", "discardReason": None,
                    "lastModified": "2026-12-15T23:00:00+03:00",
                }
                data = {"fetched_at": "2026-12-16 22:00",
                        "vacancies": {"10": {"name": "V", "company": {"name": "C"}}},
                        "topics": [topic]}
                history = h.update_negotiation_history(data)
                self.assertEqual([e["code"] for e in history["topics"]["1"]["events"]],
                                 ["RESPONSE"])
                topic2 = dict(topic, lastState="DISCARD",
                              discardReason="DISCARD_BY_EMPLOYER")
                history = h.update_negotiation_history(
                    {"fetched_at": "2026-12-17 10:00", "vacancies": data["vacancies"],
                     "topics": [topic2]})
                events = history["topics"]["1"]["events"]
                self.assertEqual(events[-1]["code"], "DISCARD:DISCARD_BY_EMPLOYER")
                self.assertEqual(events[-1]["time"], "2026-12-17 10:00")
            finally:
                h.HISTORY = old_history

    def test_render_negotiations_table_and_chat(self):
        data = {
            "fetched_at": "2026-12-16 21:40",
            "history": {"topics": {"1": {
                "vacancy_id": "10", "title": "Инженер-программист", "company": "МГУ",
                "events": [{"time": "2026-12-16 11:00",
                            "status": "Отклик отправлен / в рассмотрении",
                            "code": "RESPONSE"}]}}},
            "topics": [
                {"vacancyId": 10, "chatId": 100, "creationTime": "2026-12-16T11:00:00+03:00",
                 "lastState": "RESPONSE", "discardReason": None, "employerSubState": "NEW"},
                {"vacancyId": 20, "chatId": 200, "creationTime": "2026-12-15T23:00:00+03:00",
                 "lastState": "DISCARD", "discardReason": "DISCARD_BY_EMPLOYER"},
            ],
            "vacancies": {
                "10": {"vacancyId": 10, "name": "Инженер-программист",
                       "company": {"name": "МГУ"}, "area": {"name": "Москва"},
                       "compensation": {"from": 155000, "to": 215000, "currencyCode": "RUR",
                                        "gross": False},
                       "workFormats": ["ON_SITE"],
                       "publicationTimeIso": "2026-12-07T11:40:45+03:00"},
                "20": {"vacancyId": 20, "name": "ИИ-инженер",
                       "company": {"name": "Компания"}, "area": {"name": "Москва"},
                       "compensation": {"noCompensation": True}, "workFormats": [],
                       "publicationTimeIso": "2026-12-10T10:00:00+03:00"},
            },
            "chats": {
                "100": {"chat": {"currentParticipantId": "1", "messages": {"items": [
                    {"participantId": "1", "creationTime": "2026-12-16T11:00:00+03:00",
                     "text": "Здравствуйте, мой отклик", "participantDisplay": {"name": "Соискатель"}},
                    {"participantId": "2", "creationTime": "2026-12-16T11:34:00+03:00",
                     "text": "Благодарим за отклик", "participantDisplay": {"name": "Анна"}},
                ]}}},
                "200": {"chat": {"currentParticipantId": "1", "messages": {"items": [
                    {"participantId": "1", "creationTime": "2026-12-15T23:00:00+03:00",
                     "text": "Отклик", "participantDisplay": {"name": "Соискатель"}},
                ]}}},
            },
        }
        md = h.render_negotiations(data)
        self.assertIn("| № | Вакансия | Компания | Зарплата | Формат | Отклик | Статус | Ответ |", md)
        self.assertIn("[Инженер-программист](https://hh.ru/vacancy/10)", md)
        self.assertIn("155 000–215 000 RUR (на руки)", md)
        self.assertIn("В рассмотрении (ждём ответа)", md)
        self.assertIn("Отказ работодателя", md)
        self.assertIn("Анна: Благодарим за отклик", md)
        self.assertIn("**2026-12-16 11:00 — Вы:**", md)
        self.assertIn("**2026-12-16 11:34 — Анна (работодатель):**", md)
        self.assertIn("> Здравствуйте, мой отклик", md)
        self.assertIn("## История изменения статусов", md)
        self.assertIn("| 2026-12-16 11:00 |", md)

    def test_rendered_dom_variant(self):
        raw = ('<html><body><article data-qa="vacancy-serp__vacancy">'
               '<a data-qa="serp-item__title" href="https://hh.ru/vacancy/42?x=1">'
               '<span data-qa="serp-item__title-text">Python-разработчик</span></a>'
               '<span data-qa="vacancy-serp__vacancy-employer-text">Компания</span>'
               '</article><article data-qa="vacancy-serp__vacancy">'
               '<a href="https://hh.ru/vacancy/43" data-qa="serp-item__title">'
               '<span data-qa="serp-item__title-text">Backend</span></a>'
               '</article></body></html>')
        items = h.parse_saved_html(raw)
        self.assertEqual([i["id"] for i in items], ["42", "43"])
        self.assertEqual(items[0]["name"], "Python-разработчик")
        self.assertEqual(items[0]["company"], "Компания")


class CollectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self._old_seen = h.SEEN
        self._old_site = h.Site
        self._old_history = h.HISTORY
        self._old_cookie = h.session_cookie
        h.SEEN = self.dir / "seen.json"
        h.HISTORY = self.dir / "negotiations_history.json"
        h.Site = FakeSite
        def no_cookie(*args, **kwargs):
            raise h.ScoutError("no cookie")
        h.session_cookie = no_cookie

    def tearDown(self):
        h.SEEN = self._old_seen
        h.Site = self._old_site
        h.HISTORY = self._old_history
        h.session_cookie = self._old_cookie
        self.tmp.cleanup()

    def args(self, **over):
        base = dict(command="search", source="site", query=["q"], area="1",
                    remote_only=False, limit=2, new_only=False,
                    output=str(self.dir / "hh_vacancies.md"))
        base.update(over)
        return Namespace(**base)

    def run_collect(self, args, api=None):
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            return h.collect(api, args)

    def test_dedupe_limit_and_new_only(self):
        self.assertEqual(self.run_collect(self.args()), 0)
        report = (self.dir / "hh_vacancies.md").read_text(encoding="utf-8")
        self.assertEqual(report.count("\n## "), 2)
        self.assertIn("на сайте hh.ru без авторизации", report)
        self.assertIn("не персональные рекомендации HH", report)
        seen = json.loads((self.dir / "seen.json").read_text(encoding="utf-8"))
        self.assertEqual(seen, ["1", "2"])

        code = self.run_collect(self.args(limit=1, new_only=True))
        self.assertEqual(code, 0)
        report = (self.dir / "hh_vacancies.md").read_text(encoding="utf-8")
        self.assertEqual(report.count("\n## "), 1)
        self.assertIn("https://hh.ru/vacancy/3", report)

    def test_import_recommendations_appends_and_dedupes(self):
        report = self.dir / "hh_vacancies.md"
        report.write_text(
            "# Вакансии HH\n\nИсточник: поиск\n\nВакансий: 1\n\n"
            "## 1. Старая вакансия\n\n- Компания: ООО\n- Ссылка: https://hh.ru/vacancy/1\n",
            encoding="utf-8")
        html_file = self.dir / "recommendations.html"
        html_file.write_text(
            '<article data-qa="vacancy-serp__vacancy">'
            '<a data-qa="serp-item__title" href="https://hh.ru/vacancy/1">Инженер</a>'
            '</article>'
            '<article data-qa="vacancy-serp__vacancy">'
            '<a data-qa="serp-item__title" href="https://hh.ru/vacancy/2">'
            'Инженер ручного тестирования (командировки)</a></article>', encoding="utf-8")
        # Рекомендации не режем предфильтром: даже «плохая» по фильтрам вакансия импортируется.
        blocked = h.site_vacancy(raw_vacancy(
            "2", description="<p>Ручное тестирование. Частые командировки. Ночные смены.</p>"))
        h.Site = lambda: FakeSite(vacancies={"2": blocked})
        args = Namespace(file=str(html_file), limit=5, output=str(report))
        with contextlib.redirect_stdout(io.StringIO()):
            code = h.import_recommendations(args)
        self.assertEqual(code, 0)
        text = report.read_text(encoding="utf-8")
        self.assertIn("Вакансий: 2", text)
        self.assertEqual(text.count("https://hh.ru/vacancy/1"), 1)
        self.assertIn("https://hh.ru/vacancy/2", text)
        self.assertIn("Персональные рекомендации HH", text)
        self.assertIn("- Источник: персональные рекомендации HH", text)

    def test_import_recommendations_skips_applied(self):
        report = self.dir / "hh_vacancies.md"
        html_file = self.dir / "recommendations.html"
        html_file.write_text(
            '<article data-qa="vacancy-serp__vacancy">'
            '<a data-qa="serp-item__title" href="https://hh.ru/vacancy/2">Уже отклик</a>'
            '</article>'
            '<article data-qa="vacancy-serp__vacancy">'
            '<a data-qa="serp-item__title" href="https://hh.ru/vacancy/3">'
            'Python-разработчик</a></article>', encoding="utf-8")
        h.HISTORY.write_text(json.dumps(
            {"topics": {"t": {"vacancy_id": "2"}}}, ensure_ascii=False), encoding="utf-8")
        args = Namespace(file=str(html_file), limit=5, output=str(report))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = h.import_recommendations(args)
        self.assertEqual(code, 0)
        text = report.read_text(encoding="utf-8")
        self.assertNotIn("https://hh.ru/vacancy/2", text)
        self.assertIn("https://hh.ru/vacancy/3", text)
        self.assertIn("уже отклик", out.getvalue())

    def test_auto_fallback_on_api_403(self):
        class ForbiddenAPI:
            def get(self, path, params=None):
                raise h.APIError(403)

        args = self.args(source="auto")
        self.assertEqual(self.run_collect(args, api=ForbiddenAPI()), 0)
        report = (self.dir / "hh_vacancies.md").read_text(encoding="utf-8")
        self.assertIn("на сайте hh.ru без авторизации", report)
        self.assertEqual(report.count("\n## "), 2)


class VacancyArchiveTests(unittest.TestCase):
    def _site(self, raw="", state=None, fetch_exc=None, state_exc=None):
        class FakeSite:
            base = "https://hh.ru"

            def fetch(self, url, cookie=None):
                if fetch_exc is not None:
                    raise fetch_exc
                return raw

            def state(self, raw_value):
                if state_exc is not None:
                    raise state_exc
                return state

        return FakeSite()

    def test_vacancy_archived_variants(self):
        active = {"vacancyView": {"vacancyFull": {"vacancy": {"status": {"archived": False}}}}}
        archived = {"vacancyView": {"vacancyFull": {"vacancy": {"status": {"archived": True}}}}}
        self.assertFalse(h.vacancy_archived(self._site(state=active), "10"))
        self.assertTrue(h.vacancy_archived(self._site(state=archived), "10"))
        self.assertIsNone(h.vacancy_archived(self._site(state={"vacancyView": {}}), "10"))
        self.assertTrue(h.vacancy_archived(
            self._site(raw="<html>Вакансия в архиве</html>",
                       state_exc=h.ScoutError("Неожиданный формат страницы hh.ru — сбор остановлен.")),
            "10"))
        with self.assertRaises(h.ScoutError):
            h.vacancy_archived(
                self._site(raw="<html>другое</html>",
                           state_exc=h.ScoutError("Неожиданный формат страницы hh.ru — сбор остановлен.")),
                "10")
        self.assertTrue(h.vacancy_archived(self._site(fetch_exc=h.APIError(404)), "10"))
        with self.assertRaises(h.APIError):
            h.vacancy_archived(self._site(fetch_exc=h.APIError(500)), "10")
        self.assertEqual(
            h.vacancy_archived(self._site(fetch_exc=h.VacancyForbidden("x")), "10"),
            "forbidden")

    def test_forbidden_vacancy_page_is_not_global_block(self):
        import io
        from unittest import mock
        from urllib.error import HTTPError

        bodies = (
            '<html><div data-qa="role-forbidden-page">'
            'Вам недоступна эта вакансия. Работодатель ограничил доступ'
            '</div></html>',
            '<html><div data-qa="vacancy-status-notice__reason">'
            'Работодатель ограничил доступ к вакансии</div></html>',
        )
        for text in bodies:
            err = HTTPError("https://hh.ru/vacancy/10", 403, "Forbidden", {},
                            io.BytesIO(text.encode("utf-8")))
            with mock.patch.object(h.time, "sleep"), \
                    mock.patch.object(h, "SITE_OPENER") as opener:
                opener.open.side_effect = err
                with self.assertRaises(h.VacancyForbidden):
                    h.Site().fetch("https://hh.ru/vacancy/10")
        err2 = HTTPError("https://hh.ru/search/vacancy", 403, "Forbidden", {},
                         io.BytesIO(b"<html>blocked</html>"))
        with mock.patch.object(h.time, "sleep"), \
                mock.patch.object(h, "SITE_OPENER") as opener:
            opener.open.side_effect = err2
            with self.assertRaises(h.ScoutError) as ctx:
                h.Site().fetch("https://hh.ru/search/vacancy")
            self.assertNotIsInstance(ctx.exception, h.VacancyForbidden)

    def test_negotiation_display_status(self):
        self.assertEqual(h.negotiation_display_status({"lastState": "RESPONSE"}, True),
                         "Архив без ответа")
        self.assertEqual(h.negotiation_display_status({"lastState": "RESPONSE"}, True,
                                                      has_reply=True),
                         "В рассмотрении (ждём ответа)")
        self.assertEqual(h.negotiation_display_status(
            {"lastState": "RESPONSE"}, True, has_reply=False, reply_checked=False),
            "В рассмотрении (ждём ответа)")
        self.assertEqual(h.negotiation_display_status(
            {"lastState": "DISCARD", "discardReason": "DISCARD_BY_EMPLOYER"}, True),
            "Отказ работодателя")
        self.assertEqual(h.negotiation_display_status({"lastState": "RESPONSE"}, False),
                         "В рассмотрении (ждём ответа)")

    def test_update_history_does_not_repeat_status_after_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_history = h.HISTORY
            h.HISTORY = Path(tmp) / "negotiations_history.json"
            try:
                topic = {
                    "id": 1, "vacancyId": 10,
                    "creationTime": "2026-12-15T23:00:00+03:00",
                    "initialTopicType": "RESPONSE_BY_APPLICANT",
                    "lastState": "RESPONSE", "discardReason": None,
                    "lastModified": "2026-12-15T23:00:00+03:00",
                }
                data = {"fetched_at": "2026-12-16 22:00",
                        "vacancies": {"10": {"name": "V", "company": {"name": "C"}}},
                        "topics": [topic]}
                history = h.update_negotiation_history(data)
                events = history["topics"]["1"]["events"]
                events.append({"time": "2026-12-17 09:00",
                               "status": "Вакансия в архиве", "code": "ARCHIVED"})
                h.save(h.HISTORY, history)
                again = h.update_negotiation_history(dict(data, fetched_at="2026-12-17 10:00"))
                self.assertEqual([e["code"] for e in again["topics"]["1"]["events"]],
                                 ["RESPONSE", "ARCHIVED"])
                changed = h.update_negotiation_history({
                    "fetched_at": "2026-12-17 11:00",
                    "vacancies": data["vacancies"],
                    "topics": [dict(topic, lastState="DISCARD",
                                    discardReason="DISCARD_BY_EMPLOYER")],
                })
                self.assertEqual([e["code"] for e in changed["topics"]["1"]["events"]],
                                 ["RESPONSE", "ARCHIVED", "DISCARD:DISCARD_BY_EMPLOYER"])
            finally:
                h.HISTORY = old_history


if __name__ == "__main__":
    unittest.main()
