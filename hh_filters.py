#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Фильтры, ранжирование и гео-проверки вакансий HH.

Чистые функции без сети и дискового состояния; выделены из hh_scout.py,
чтобы фильтрацию и приоритеты можно было тестировать и переиспользовать отдельно.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from html.parser import HTMLParser

BAD_TITLE_PATTERNS = [
    r"категорийн", r"директор категори", r"\bдиректор\b", r"руководител", r"начальник",
    r"менеджер по закуп", r"менеджер по продаж", r"отдел продаж", r"бухгалт",
    r"юрист", r"адвокат", r"маркетолог", r"маркетинг", r"\bhr\b", r"рекрут", r"кадров",
    r"продавец", r"кассир", r"курьер", r"водитель", r"повар", r"официант", r"врач",
    r"медсестр", r"фармацевт", r"ветеринар", r"строител", r"сварщик", r"электрик",
    r"сантехник", r"машинист", r"диспетчер", r"\bлогист\b", r"экспедитор", r"охранник",
    r"уборщ", r"секретар", r"офис-менеджер", r"помощник руководителя", r"преподаватель",
    r"учитель", r"воспитатель", r"тренер", r"промоутер", r"мерчендайз", r"кладовщик",
    r"комплектовщик", r"грузчик", r"оператор\s+(?:call|колл|контакт)", r"колл-центр",
    r"контакт-центр",
    # внедрение на объектах заказчиков, пусконаладка, промышленная автоматизация
    r"пусконалад", r"наладчик", r"монтажник", r"электромонтаж", r"слаботочн",
    r"асу[\s-]*тп", r"кипиа", r"кип\s+и\s+а", r"\bплк\b", r"технологическ\w+\s+процесс",
    # presales / продажи / консалтинг / работа с клиентами
    r"presales", r"pre-sales", r"пресейл", r"консалтинг", r"консультант",
    r"продаж", r"\bsales\b", r"\bменеджер\b", r"customer\s+success", r"клиент",
    # поддержка, сопровождение без разработки, системное администрирование
    r"техническ\w+\s+поддержк", r"техподдержк", r"\bsupport\b", r"helpdesk",
    r"хелпдеск", r"service\s*desk", r"сервис-деск", r"\b2\s*[-\s]?я?\s*лини",
    r"втор[аоуы][а-яё]*\s+лини", r"системн\w+\s+администратор", r"сисадмин",
    r"sysadmin", r"администратор", r"единственн",
]
OTHER_LANG_RE = re.compile(
    r"\bjava\b|\bjavascript\b|\bjs\b|\breact\b|\b1с\b|\b1c\b|\.net\b|c#"
    r"|\bphp\b|\bruby\b|\bkotlin\b|\bswift\b|\bgolang\b|\bgo\b|[cс]\+\+"
    r"|\brust\b|\bscala\b|\bperl\b|\bdart\b|\belixir\b|\bvba\b|\bexcel\b", re.I)
TARGET_TECH_RE = re.compile(r"python|питон|\bии\b|\bai\b|\bllm\b|агент", re.I)
DOMAIN_TECH_RE = re.compile(
    r"измерительн|прибор|научн\w*\s+оборудован|аппаратно-программн|метролог|датчик|сенсор|\bапк\b",
    re.I)
SOLE_DEV_RE = re.compile(
    r"единственн\w*\s+(?:it[- ]?|ит[- ]?)?(?:специалист|разработчик|программист|инженер)"
    r"|будете\s+единственн|станете\s+единственн|вести\s+разработку\s+в\s+одиночку"
    r"|нет\s+(?:других\s+)?(?:разработчиков|программистов|it-специалистов)", re.I)
CLIENT_SITE_RE = re.compile(
    r"на\s+объектах?\s+заказчик|на\s+территории\s+заказчик|внедрени\w*\s+у\s+заказчик"
    r"|выезд\w*\s+к\s+заказчик|работа\s+на\s+объекте\s+заказчика", re.I)
MANUAL_TEST_RE = re.compile(
    r"ручн\w*\s+тестир|manual\s+qa|manual\s+testing|тестирование\s+вручную", re.I)
MANUAL_TITLE_RE = re.compile(
    r"ручн\w*\s+тестир|manual\s+qa|manual\s+testing|тестировщик", re.I)
FIRST_LINE_RE = re.compile(
    r"\b1\s*[-\s]?я?\s*лини|перв[аоуы][а-яё]*\s+лини|\bl1\b|helpdesk|хелпдеск", re.I)
TRIP_RE = re.compile(r"командировк|разъездн|в\s+разъезд|частые\s+поездк", re.I)
NIGHT_RE = re.compile(
    r"ночн\w*\s+(?:смен|дежурств|график|работ)|\bночь\b\s*\d|\bночью\b|суточн\w*\s+дежурств",
    re.I)
NEGATION_BEFORE_RE = re.compile(
    r"(?:без|не|нет|никаких|исключ\w*)\s+"
    r"(?:обязательн\w*\s+|частых\s+|дальних\s+|регулярных\s+|ежедневных\s+)?$", re.I)
NEGATION_AFTER_RE = re.compile(
    r"^[\s—–-]*(?:нет\b|не\s+(?:требу|предусмотр|нужн|обязательн|предполаг)|отсутств)",
    re.I)
def _station_norm(value):
    value = (value or "").lower().replace("ё", "е")
    return re.sub(r"[^а-яa-z0-9]+", " ", value).strip()

def _coord_from(obj):
    if not isinstance(obj, dict):
        return None
    try:
        lat = float(obj.get("lat", obj.get("@lat")))
        lng = float(obj.get("lng", obj.get("@lng")))
    except (TypeError, ValueError):
        return None
    if -90 <= lat <= 90 and -180 <= lng <= 180:
        return (lat, lng)
    return None

def haversine_km(a, b):
    from math import radians, sin, cos, asin, sqrt
    lat1, lon1 = map(radians, a)
    lat2, lon2 = map(radians, b)
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    h = sin(dlat / 2) ** 2 + cos(lat1) * cos(lat2) * sin(dlon / 2) ** 2
    return 2 * 6371.0 * asin(sqrt(h))

def site_address_meta(address):
    """Координаты офиса и список станций метро с координатами из адреса HH."""
    if not isinstance(address, dict):
        return None, []
    coords = _coord_from(address.get("marker"))
    if coords is None:
        map_data = address.get("mapData")
        if isinstance(map_data, str) and map_data:
            try:
                parsed = json.loads(map_data)
                coords = _coord_from(((parsed.get("points") or {}).get("marker")))
            except (ValueError, AttributeError):
                pass
    metro_obj = address.get("metroStations") or {}
    stations = metro_obj.get("metro") if isinstance(metro_obj, dict) else metro_obj
    if isinstance(stations, dict):
        stations = [stations]
    result = []
    for station in stations or []:
        if not isinstance(station, dict):
            continue
        name = station.get("name") or station.get("@name") or ""
        result.append({"name": str(name), "coord": _coord_from(station)})
    return coords, result

def walking_minutes_from_text(text):
    values = []
    for pattern in (r"(\d{1,2})\s*мин\w*\s+пешком", r"пешком\s*[-—–]?\s*(\d{1,2})\s*мин\w*"):
        for match in re.finditer(pattern, text or "", re.I):
            try:
                values.append(int(match.group(1)))
            except ValueError:
                pass
    return min(values) if values else None

def moscow_office_ok(address_text, stations, coords=None, description=""):
    """Офис в Москве подходит, если время пешком до метро не больше 15 минут.

    Если время пешком неизвестно, офис не отсекается: окончательное решение —
    за карточкой вакансии и оценкой ИИ.
    """
    stations = stations or []
    walk_min = None
    if coords and stations:
        distances = [haversine_km(coords, s["coord"]) * 1000.0
                     for s in stations if isinstance(s, dict) and s.get("coord")]
        if distances:
            walk_min = min(distances) / 80.0  # ~4.8 км/ч пешком
    if walk_min is None:
        walk_min = walking_minutes_from_text(description)
    return walk_min is None or walk_min <= 15

def site_address_text(address):
    if not isinstance(address, dict):
        return ""
    if address.get("displayName"):
        text = str(address.get("displayName"))
    else:
        text = ", ".join(str(address.get(k)) for k in ("city", "street", "building")
                         if address.get(k))
    metro = address.get("metroStations") or {}
    stations = metro.get("metro") if isinstance(metro, dict) else None
    if isinstance(stations, dict):
        stations = [stations]
    extra = []
    for station in stations or []:
        if isinstance(station, dict) and station.get("name"):
            station_name = str(station["name"])
            if station_name.lower() not in text.lower():
                extra.append(station_name)
    if extra:
        text = (text + ", метро " + ", ".join(extra)).strip(", ")
    return text

def site_list_formats(item):
    codes = []
    for entry in item.get("workFormats") or []:
        if isinstance(entry, dict):
            codes.extend(entry.get("workFormatsElement") or [])
        elif isinstance(entry, str):
            codes.append(entry)
    return codes

def geo_allowed(area_name, formats, address_text, remote_only=False,
                coords=None, metro=None, description=""):
    if not formats:
        return True  # формат не указан в выдаче — не отсекаем, проверим в карточке
    if "REMOTE" in formats:
        return True
    if remote_only:
        return False
    if area_name == "Москва":
        if "HYBRID" in formats:
            return True
        if "ON_SITE" in formats and moscow_office_ok(
                address_text, metro, coords, description):
            return True
    return False

def contains_positive(text, regex):
    for match in regex.finditer(text):
        before = text[max(0, match.start() - 50):match.start()]
        after = text[match.end():match.end() + 50]
        if NEGATION_BEFORE_RE.search(before) or NEGATION_AFTER_RE.search(after):
            continue
        return True
    return False

def title_blocked(title):
    low = (title or "").lower()
    if FIRST_LINE_RE.search(low):
        return True
    if MANUAL_TITLE_RE.search(low) and not re.search(r"авто", low):
        return True
    if any(re.search(pattern, low) for pattern in BAD_TITLE_PATTERNS):
        return True
    # «Внедрение» не блокируем само по себе, если это разработка/ИИ/автоматизация
    # внутренних процессов; внедрение сторонних продуктов у заказчиков — блокируем.
    if "внедрен" in low and not re.search(
            r"разработ|программист|\bии\b|\bai\b|\bllm\b|агент|автоматизац|внутренн|бизнес-процесс",
            low):
        return True
    if "сопровожд" in low and not re.search(r"разработ|программист|\bdeveloper\b", low):
        return True
    if "поддержк" in low and not re.search(r"разработ|программист|\bdeveloper\b", low):
        return True
    # Явно другой основной язык (Java, JS/React, 1С, .NET и т. п.) без Python/ИИ/автоматизации;
    # исключение — приборы, научное оборудование, АПК (приоритетное направление поиска).
    if (OTHER_LANG_RE.search(low) and not TARGET_TECH_RE.search(low)
            and not DOMAIN_TECH_RE.search(low)):
        return True
    return False

INTERN_TITLE_RE = re.compile(
    r"стаж[её]р|стажировк|\btrainee\b|\bintern(?:ship)?\b", re.I)
JUNIOR_TITLE_RE = re.compile(r"\bjunior\b|junior\+|джун", re.I)
# Приоритетные названия: только конкретные роли/фразы, а не любое слово «инженер».
PRIORITY_TITLE_RE = re.compile(
    r"full[\s-]*stack\s+engineer"
    r"|software\s+engineer"
    r"|\bai(?:\s*/\s*ml)?[\s-]*engineer\b"
    r"|\b(?:ai|ии)[\s-]*разработчик"
    r"|вайб[\s-]*кодер|vibe[\s-]*coder"
    r"|инженер[\s-]*разработчик",
    re.I,
)
DEV_TITLE_RE = re.compile(r"разработ|программист|\bdeveloper\b", re.I)
LEVEL_TITLE_RE = re.compile(r"\bsenior\b|\bmiddle\b|ведущ|\blead\b|главн", re.I)


def role_priority(title):
    """Группа приоритета очереди (меньше — раньше).

    0 — Junior (без стажировок),
    1 — приоритетные названия: Full-stack Engineer, Software Engineer, AI Engineer,
        AI-разработчик, вайбкодер, инженер-разработчик,
    2 — разработчик/программист/developer,
    3 — Middle/Senior/Lead-разработчик,
    4 — смежные роли,
    5 — стажировки/интернатуры (в самом конце очереди).
    """
    low = (title or "").lower()
    if INTERN_TITLE_RE.search(low):
        return 5
    if JUNIOR_TITLE_RE.search(low):
        return 0
    if PRIORITY_TITLE_RE.search(low):
        return 1
    dev = DEV_TITLE_RE.search(low)
    level = LEVEL_TITLE_RE.search(low)
    if dev and not level:
        return 2
    if dev and level:
        return 3
    return 4


def site_publication_ts(item):
    """Время публикации из элемента выдачи hh.ru (unix-секунды; 0 — если нет)."""
    values = []
    pub = item.get("publicationTime")
    if isinstance(pub, dict):
        values.extend([pub.get("@timestamp"), pub.get("$")])
    elif pub:
        values.append(pub)
    values.extend([item.get("publicationTimeIso"), item.get("creationTime")])
    for value in values:
        if value is None or value == "":
            continue
        if isinstance(value, (int, float)):
            return int(value)
        if isinstance(value, str):
            text = value.strip()
            if text.isdigit():
                return int(text)
            try:
                return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())
            except ValueError:
                continue
    return 0

def company_agency(company):
    company = company or {}
    return (company.get("category") or company.get("@category")) == "AGENCY"

def site_item_allowed(item, args):
    if title_blocked(item.get("name")):
        return False
    if company_agency(item.get("company")):
        return False
    address = item.get("address") or {}
    coords, stations = site_address_meta(address)
    area_name = (item.get("area") or {}).get("name") or ""
    return geo_allowed(area_name, site_list_formats(item),
                       site_address_text(address), getattr(args, "remote_only", False),
                       coords, stations)

def vacancy_allowed(v, remote_only=False):
    if title_blocked(v.get("name")):
        return False
    if company_agency(v.get("employer")):
        return False
    body = clean(v.get("description"))
    if contains_positive(body, MANUAL_TEST_RE):
        return False
    if contains_positive(body, TRIP_RE):
        return False
    if contains_positive(body, NIGHT_RE):
        return False
    if contains_positive(body, SOLE_DEV_RE):
        return False
    if contains_positive(body, CLIENT_SITE_RE):
        return False
    codes = v.get("work_format_codes")
    if codes is not None:
        area_name = (v.get("area") or {}).get("name") or ""
        address_text = (v.get("address") or {}).get("raw") or ""
        if not geo_allowed(area_name, codes, address_text, remote_only,
                           v.get("_coords"), v.get("_metro"), body):
            return False
    return True

class PlainHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.skip += 1
        if not self.skip:
            if tag == "li":
                self.parts.append("\n- ")
            elif tag in {"p", "div", "br", "ul", "ol", "h1", "h2", "h3", "h4", "tr"}:
                self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style"} and self.skip:
            self.skip -= 1
        if not self.skip and tag in {"p", "div", "li", "ul", "ol", "h1", "h2", "h3", "h4", "tr"}:
            self.parts.append("\n")

    def handle_data(self, text):
        if not self.skip:
            self.parts.append(re.sub(r"\s+", " ", text))

    def text(self):
        lines = [line.strip() for line in "".join(self.parts).splitlines()]
        return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()

def clean(raw):
    parser = PlainHTML()
    parser.feed(raw or "")
    parser.close()
    return parser.text()
