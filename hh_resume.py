#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Чтение актуального резюме из профиля HH (read-only, по cookie-сессии).

Только стандартная библиотека. Ничего не сохраняет и не изменяет в профиле HH;
персональные контакты (email, телефоны, ФИО, Telegram-идентификаторы, ссылки на
личные профили, паспорт/ИНН/СНИЛС и т.п.) не извлекаются из карточки контактов
и дополнительно вычищаются из свободного текста перед передачей в LLM.
"""
from __future__ import annotations

import json
import re
from html import unescape as html_unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote

import hh_scout as hs

log = None  # заполняется hh_ai при необходимости

EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
PHONE_RE = re.compile(r"(?<!\d)\+?\d[\d\s().-]{7,}\d(?!\d)")
TELEGRAM_LINK_RE = re.compile(
    r"(?i)(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog|tg://)[^\s<>()\"']+"
    r"|\b(?:t\.me|telegram\.me)/[^\s<>()\"']+")
PROFILE_LINK_RE = re.compile(
    r"(?i)\b(?:vk\.com|github\.com|gitlab\.com|linkedin\.com|hh\.ru|habr\.com|"
    r"ok\.ru|facebook\.com|instagram\.com|youtube\.com)/[^\s<>()\"']+")
URL_RE = re.compile(r"(?i)\b(?:https?://|www\.)[^\s<>()\"']+")
TELEGRAM_LABEL_RE = re.compile(
    r"(?i)\b(?:telegram|телеграм|tg)\s*[:\-—]\s*@?[A-Za-z0-9_]{3,}\b")
HANDLE_RE = re.compile(r"(?<![\w.+-])@[A-Za-z0-9_]{3,}\b")
PATRONYMIC_FIO_RE = re.compile(
    r"\b[А-ЯЁ][а-яё-]+\s+[А-ЯЁ][а-яё-]+\s+"
    r"[А-ЯЁ][а-яё-]+(?:вич|евич|ич|овна|евна|ична|инична)\b")
INITIALS_FIO_RE = re.compile(r"\b[А-ЯЁ]\.\s?[А-ЯЁ]\.\s?[А-ЯЁ][а-яё-]+\b")
PERSONAL_LABEL_RE = re.compile(
    r"(?i)\b(?:паспорт(?:\s+РФ)?|инн|снилс|дата\s+рождения|"
    r"место\s+рождения|адрес\s+проживания|прописка|семейное\s+положение)\b"
    r"\s*[:\-—]?\s*[^\n.;,]+"
    r"|\bд\.\s?р\.\s*[:\-—]?\s*[^\n.;,]+")
UI_TAIL_RE = re.compile(
    r"(?:\s*(?:Посмотреть всё|Посмотреть все|Указать уровни|Редактировать|Свернуть|Развернуть))+\s*$")
STATE_RE = re.compile(r'<template[^>]*id="HH-Lux-InitialState"[^>]*>(.*?)</template>', re.S)

VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input",
             "link", "meta", "param", "source", "track", "wbr"}
SKIP_TEXT_TAGS = {"script", "style", "noscript", "template"}


class ResumeError(Exception):
    """Не удалось получить или разобрать резюме из профиля HH."""


class ResumeBlocked(ResumeError):
    """HH ограничил доступ (CAPTCHA/403/429) — запросы к HH нужно прекратить."""

    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


def _is_block_text(text):
    low = str(text or "").lower()
    return ("captcha" in low or "http 403" in low or "http 429" in low
            or "http 401" in low)


def _is_captcha_html(raw):
    low = str(raw or "").lower()
    return "captcha" in low or ("робот" in low and "подтверд" in low)


def _blocked_error(exc):
    retry_after = getattr(exc, "retry_after", None)
    if isinstance(exc, hs.APIError) and exc.status in (401, 403, 429):
        return ResumeBlocked(f"доступ к hh.ru ограничен ({exc})",
                             retry_after=retry_after)
    if _is_block_text(str(exc)):
        return ResumeBlocked(f"доступ к hh.ru ограничен ({exc})",
                             retry_after=retry_after)
    return None


def _one_line(value):
    return " ".join(str(value or "").split())


def _name_variants(names):
    variants = set()
    for value in names or []:
        text = _one_line(value)
        if not text:
            continue
        variants.add(text)
        for part in text.split():
            if len(part) >= 3:
                variants.add(part)
    return sorted(variants, key=len, reverse=True)


def _scrub_known_names(text, names):
    for name in _name_variants(names):
        pattern = re.compile(
            r"(?i)(?<![А-Яа-яЁёA-Za-z0-9])" + re.escape(name)
            + r"(?![А-Яа-яЁёA-Za-z0-9])")
        text = pattern.sub("[ФИО скрыто]", text)
    return text


def known_names_from_states(*states):
    """Извлечь ФИО/части имени из состояния HH (только для вычистки из текста)."""
    out = set()
    holders = []
    for state in states:
        if not isinstance(state, dict):
            continue
        holders.extend([state.get("account"), state.get("hhidAccount")])
        profile = state.get("applicantProfile")
        if isinstance(profile, dict):
            holders.append(profile.get("fields"))
    for holder in holders:
        if not isinstance(holder, dict):
            continue
        for key in ("firstName", "middleName", "lastName",
                    "first_name", "middle_name", "last_name"):
            value = _one_line(holder.get(key))
            if 2 <= len(value) <= 80:
                out.add(value)
    return sorted(out)


def scrub_contacts(text, names=None):
    """Убрать персональные данные из произвольного текста перед отправкой в LLM."""
    text = str(text or "")
    text = PATRONYMIC_FIO_RE.sub("[ФИО скрыто]", text)
    text = INITIALS_FIO_RE.sub("[ФИО скрыто]", text)
    text = _scrub_known_names(text, names)
    text = EMAIL_RE.sub("[email скрыт]", text)
    text = TELEGRAM_LINK_RE.sub("[telegram скрыт]", text)
    text = PROFILE_LINK_RE.sub("[ссылка скрыта]", text)
    text = URL_RE.sub("[ссылка скрыта]", text)
    text = TELEGRAM_LABEL_RE.sub("[telegram скрыт]", text)
    text = HANDLE_RE.sub("[идентификатор скрыт]", text)

    def _phone(match):
        digits = re.sub(r"\D", "", match.group(0))
        return "[телефон скрыт]" if len(digits) >= 10 else match.group(0)

    text = PHONE_RE.sub(_phone, text)
    text = PERSONAL_LABEL_RE.sub("[персональные данные скрыты]", text)
    return text


_EXPERIENCE_16_PATTERNS = (
    (re.compile(r"(?i)\b(?:более(?:\s+чем)?|свыше)\s+16[\s\-‑]*летним\s+опытом\b"),
     "большим опытом"),
    (re.compile(r"(?i)\b16[\s\-‑]*летним\s+опытом\b"), "большим опытом"),
    (re.compile(r"(?i)\b16[\s\-‑]*летний\s+опыт\b"), "большой опыт"),
    (re.compile(r"(?i)\b(?:более(?:\s+чем)?|свыше)\s+16[\s\-‑]*(?:лет|года|год)\s+опыта\b"),
     "большой опыт"),
    (re.compile(r"(?i)\b16\+?\s*(?:лет|года|год)\s+опыта\b"), "большой опыт"),
    (re.compile(r"(?i)\b16[\s\-‑]*(?:лет|года|год)\s+опыта\b"), "большой опыт"),
    (re.compile(r"(?i)\b16\s+лет\s+и\s+\d+\s+[а-яё]+\b"), "большой опыт"),
    (re.compile(r"(?i)\b(?:более(?:\s+чем)?|свыше)\s+16\s+лет\s+работал(?:а|и)?\b"),
     "большой опыт работы"),
    (re.compile(r"(?i)\b(?:более(?:\s+чем)?|свыше)\s+16\s+лет\s+занимал(?:ся|ась)\b"),
     "большой опыт: занимался"),
    (re.compile(r"(?i)\b16\s+лет\s+работал(?:а|и)?\b"), "большой опыт работы"),
    (re.compile(r"(?i)\b16\s+лет\s+занимал(?:ся|ась)\b"), "большой опыт: занимался"),
    (re.compile(r"(?i)\b(?:более(?:\s+чем)?|свыше)\s+16[\s\-‑]*(?:лет|года|год|годами)\b"),
     "большой опыт"),
    (re.compile(r"(?i)\b16\+?\s*(?:лет|года|год|годами)\b"), "большой опыт"),
    (re.compile(r"(?i)\b16[\s\-‑]*летним\b"), "большим"),
)


def soften_experience_text(text):
    """Заменить указание «16 лет» на формулировку «большой опыт» (для ИИ и резюме)."""
    value = str(text or "")
    for pattern, replacement in _EXPERIENCE_16_PATTERNS:
        value = pattern.sub(replacement, value)
    return value


def clean_profile_text(text, names=None):
    text = _one_line(text)
    for _ in range(3):
        new = UI_TAIL_RE.sub("", text)
        if new == text:
            break
        text = new
    text = scrub_contacts(text, names=names)
    text = soften_experience_text(text)
    return text.strip(" -—")


class _Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag, attrs, parent=None):
        self.tag = tag
        self.attrs = dict(attrs)
        self.children = []
        self.parent = parent

    def text(self):
        parts = []
        stack = [self]
        while stack:
            node = stack.pop()
            if isinstance(node, str):
                if node:
                    parts.append(node)
            elif node.tag not in SKIP_TEXT_TAGS:
                stack.extend(reversed(node.children))
        return re.sub(r"\s+", " ", " ".join(parts)).strip()

    def iter(self):
        stack = [self]
        while stack:
            node = stack.pop()
            if isinstance(node, _Node):
                yield node
                stack.extend(reversed(node.children))


class _TreeBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("root", [])
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, attrs, self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.stack[-1].children.append(_Node(tag, attrs, self.stack[-1]))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def initial_state(raw):
    match = STATE_RE.search(raw or "")
    if not match:
        return None
    try:
        value = json.loads(html_unescape(match.group(1)))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _title_text(title):
    if isinstance(title, str):
        return _one_line(title)
    if isinstance(title, list):
        return " ".join(filter(None, (_title_text(x) for x in title)))
    if isinstance(title, dict):
        for key in ("string", "text", "value", "title"):
            if isinstance(title.get(key), str):
                return _one_line(title[key])
        return " ".join(filter(None, (_title_text(v) for v in title.values())))
    return _one_line(title)


def _as_number(value):
    try:
        if isinstance(value, bool):
            return 0
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def choose_resume_from_state(state, config_resume_id=""):
    """Выбрать резюме: по resume_id из config.json, иначе самое свежее по обновлению."""
    items = (state or {}).get("applicantResumes") if isinstance(state, dict) else None
    if not isinstance(items, list) or not items:
        raise ResumeError(
            "В профиле HH не найдено резюме (проверьте session_cookie.txt или формат страницы).")
    entries = []
    for item in items:
        if not isinstance(item, dict):
            continue
        attrs = item.get("_attributes") or {}
        resume_hash = str(attrs.get("hash") or "")
        resume_num = str(attrs.get("id") or "")
        title = _title_text(item.get("title"))
        updated = max(_as_number(attrs.get("lastEditTime")),
                      _as_number(attrs.get("updated")),
                      _as_number(attrs.get("created")))
        entries.append({"key": resume_hash or resume_num, "hash": resume_hash,
                        "id": resume_num, "title": title, "updated": updated})
    if not entries:
        raise ResumeError("В профиле HH нет доступных резюме.")
    wanted = str(config_resume_id or "").strip()
    if wanted:
        for entry in entries:
            if wanted in (entry["hash"], entry["id"], entry["key"]):
                return entry
    return max(entries, key=lambda e: e["updated"])


def parse_resume_html(raw, names=None):
    """Извлечь профессиональные разделы из HTML страницы /resume/<hash>."""
    if not raw or "resume" not in raw.lower():
        raise ResumeError("hh.ru вернул пустую или неожиданную страницу резюме.")
    parser = _TreeBuilder()
    try:
        parser.feed(raw)
        parser.close()
    except Exception as exc:  # noqa: BLE001 — HTMLParser редко, но может упасть на мусоре
        raise ResumeError(f"Не удалось разобрать HTML резюме: {exc}") from None
    root = parser.root
    name_list = list(names or [])

    def clean(text):
        return clean_profile_text(text, names=name_list)

    def nodes(qa):
        return [n for n in root.iter() if n.attrs.get("data-qa") == qa]

    title = ""
    for node in root.iter():
        if node.tag == "h1":
            title = clean(node.text())
            if title:
                break

    pos_nodes = nodes("resume-block-title-position")
    if not title and pos_nodes:
        title = clean(pos_nodes[0].text())

    salary_nodes = nodes("resume-block-salary")
    conditions = clean(salary_nodes[0].text()) if salary_nodes else ""
    if not conditions and pos_nodes:
        pos_text = clean(pos_nodes[0].text())
        if title and pos_text.startswith(title):
            pos_text = pos_text[len(title):].strip(" ·—-")
        conditions = pos_text

    about = " ".join(filter(None, (clean(n.text())
                                   for n in nodes("resume-about-card")))).strip()

    experience = []
    for node in nodes("profile-experience-company-card"):
        text = clean(node.text())
        if text:
            experience.append(text)

    education = []
    for node in nodes("resume-list-card-education"):
        text = clean(node.text())
        text = re.sub(r"^Образование\s*", "", text).strip()
        if text:
            education.append(text)

    skills = []
    for node in root.iter():
        qa = node.attrs.get("data-qa") or ""
        if qa.startswith("skill-tag-"):
            skill = clean(node.text())
            if skill and skill not in skills:
                skills.append(skill)

    profile = {
        "title": title,
        "conditions": conditions,
        "about": about,
        "experience": experience,
        "education": education,
        "skills": skills,
    }
    if not (title or about or experience or education or skills):
        raise ResumeError(
            "Страница резюме HH не содержит распознаваемых профессиональных разделов.")
    return profile


def normalize_resume_profile(data, names=None):
    """Оставить только профессиональные поля (для фикстур/JSON-файла)."""
    if not isinstance(data, dict):
        raise ResumeError("Резюме должно быть JSON-объектом.")
    name_list = list(names or [])

    def clean(text):
        return clean_profile_text(text, names=name_list)

    def as_list(value):
        if value is None:
            return []
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list):
            raise ResumeError("Поле опыта/образования/навыков должно быть списком.")
        out = []
        for item in value:
            text = clean(item)
            if text:
                out.append(text)
        return out

    profile = {
        "title": clean(data.get("title") or ""),
        "conditions": clean(data.get("conditions") or ""),
        "about": clean(data.get("about") or ""),
        "experience": as_list(data.get("experience")),
        "education": as_list(data.get("education")),
        "skills": as_list(data.get("skills")),
    }
    if not any((profile["title"], profile["about"], profile["experience"],
                profile["education"], profile["skills"])):
        raise ResumeError("В резюме нет профессиональных данных.")
    return profile


def load_resume_json(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ResumeError(f"Не удалось прочитать JSON резюме {path}: {exc}") from None
    return normalize_resume_profile(data)


def fetch_resume_profile(site=None, cookie=None, config_path=None):
    """Свежее резюме из авторизованного профиля HH (только GET, без сохранения)."""
    config = {}
    cfg_path = Path(config_path) if config_path else hs.CONFIG
    try:
        if cfg_path.exists():
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                config = data
    except (OSError, ValueError):
        config = {}
    if cookie is None:
        cookie = hs.session_cookie()
    if site is None:
        site = hs.Site()
    try:
        try:
            raw = site.fetch(site.base + "/applicant/resumes", cookie=cookie)
        except hs.ScoutError as exc:
            blocked = _blocked_error(exc)
            if blocked is not None:
                raise blocked from None
            raise ResumeError(str(exc)) from None
        state = initial_state(raw)
        if state is None:
            if _is_captcha_html(raw):
                raise ResumeBlocked(
                    "hh.ru показал проверку (CAPTCHA) при запросе списка резюме")
            raise ResumeError(
                "hh.ru не вернул список резюме (сессия HH истекла или изменился формат страницы).")
        chosen = choose_resume_from_state(state, config.get("resume_id") or "")
        key = chosen.get("key") or ""
        if not key:
            raise ResumeError("Не удалось определить идентификатор резюме.")
        try:
            raw_page = site.fetch(site.base + "/resume/" + quote(key, safe=""),
                                  cookie=cookie)
        except hs.ScoutError as exc:
            blocked = _blocked_error(exc)
            if blocked is not None:
                raise blocked from None
            raise ResumeError(str(exc)) from None
        if _is_captcha_html(raw_page) and "resume-about-card" not in raw_page:
            raise ResumeBlocked(
                "hh.ru показал проверку (CAPTCHA) при запросе страницы резюме")
        names = set(known_names_from_states(state, initial_state(raw_page)))
        profile = parse_resume_html(raw_page, names=sorted(names))
    except ResumeError:
        raise
    except hs.ScoutError as exc:
        raise ResumeError(str(exc)) from None
    if not profile.get("title") and chosen.get("title"):
        profile["title"] = clean_profile_text(chosen["title"])
    return profile
