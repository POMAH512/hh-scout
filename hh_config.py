#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Конфигурация и пути HH Scout, вычисляемые из переменных окружения.

Модуль без побочных эффектов: `Paths.from_env()` и `DailyConfig.from_env()`
читают окружение в момент вызова, поэтому тесты и CLI могут подменять env
или передавать свой словарь. Часовой пояс и хелперы локального времени
(Москва) общие для всех модулей.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python без zoneinfo/tzdata
    ZoneInfo = None


def default_data_dir(env=None) -> Path:
    """Каталог данных: HH_DATA_DIR, LOCALAPPDATA/HHScout или ~/.config/hh-scout."""
    source = os.environ if env is None else env
    override = str(source.get("HH_DATA_DIR", "") or "").strip()
    if override:
        return Path(override).expanduser()
    local = str(source.get("LOCALAPPDATA", "") or "").strip()
    if local:
        return Path(local) / "HHScout"
    return Path.home() / ".config" / "hh-scout"


@dataclass(frozen=True)
class Paths:
    """Пути всех файлов и каталогов, которыми пользуются модули HH Scout."""

    data_dir: Path
    reports_dir: Path
    daily_state: Path
    pending: Path
    lock: Path
    seen: Path
    history: Path
    config: Path
    cookie: Path
    token: Path
    usage: Path
    to_bot: Path
    to_hh: Path

    @classmethod
    def from_env(cls, env=None) -> "Paths":
        source = os.environ if env is None else env
        data = default_data_dir(source)
        return cls(
            data_dir=data,
            reports_dir=data / "reports",
            daily_state=data / "daily_state.json",
            pending=data / "pending_delivery.json",
            lock=data / "run.lock",
            seen=data / "seen.json",
            history=data / "negotiations_history.json",
            config=data / "config.json",
            cookie=data / "session_cookie.txt",
            token=data / "token.json",
            usage=data / "ai_usage.json",
            to_bot=Path(str(source.get("HH_MAILBOX_TO_BOT", "/mailbox/to_bot"))),
            to_hh=Path(str(source.get("HH_MAILBOX_TO_HH", "/mailbox/to_hh"))),
        )


def _env_int(env, name, default):
    raw = env.get(name)
    if raw is None or not str(raw).strip():
        return int(default)
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        raise ValueError(f"Некорректное значение {name}: {raw!r}") from None


def _env_float(env, name, default):
    raw = env.get(name)
    if raw is None or not str(raw).strip():
        return float(default)
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        raise ValueError(f"Некорректное значение {name}: {raw!r}") from None


@dataclass(frozen=True)
class DailyConfig:
    """Параметры ежедневного прогона и планировщика (переменные HH_*)."""

    chat_id: int = 0
    schedule_raw: str = "09:00,15:00,21:00"
    search_limit: int = 25
    rec_limit: int = 50
    rec_pages: int = 1
    retry_attempts: int = 4
    retry_base: float = 2.0
    retry_factor: float = 2.0
    retry_max: float = 60.0
    block_base_hours: float = 6.0
    block_max_hours: float = 48.0
    summary_max_mb: float = 20.0

    @classmethod
    def from_env(cls, env=None) -> "DailyConfig":
        source = os.environ if env is None else env
        chat_raw = str(source.get("HH_CHAT_ID", "") or "").strip()
        return cls(
            chat_id=int(chat_raw) if chat_raw.isdigit() else 0,
            schedule_raw=str(source.get("HH_SCHEDULE", "09:00,15:00,21:00")),
            search_limit=_env_int(source, "HH_SEARCH_LIMIT", 25),
            rec_limit=_env_int(source, "HH_RECOMMEND_LIMIT", 50),
            rec_pages=_env_int(source, "HH_RECOMMEND_PAGES", 1),
            retry_attempts=_env_int(source, "HH_RETRY_ATTEMPTS", 4),
            retry_base=_env_float(source, "HH_RETRY_BASE", 2.0),
            retry_factor=_env_float(source, "HH_RETRY_FACTOR", 2.0),
            retry_max=_env_float(source, "HH_RETRY_MAX", 60.0),
            block_base_hours=_env_float(source, "HH_BLOCK_BASE_HOURS", 6.0),
            block_max_hours=_env_float(source, "HH_BLOCK_MAX_HOURS", 48.0),
            summary_max_mb=max(0.001, _env_float(source, "HH_SUMMARY_MAX_MB", 20.0)),
        )


def make_tz():
    if ZoneInfo is not None:
        try:
            return ZoneInfo("Europe/Moscow")
        except Exception:
            pass
    return timezone(timedelta(hours=3))


TZ = make_tz()


def now_local() -> datetime:
    return datetime.now(TZ)


def now_naive() -> datetime:
    return now_local().replace(tzinfo=None)


def parse_local(value):
    """Разобрать локальную метку 'YYYY-MM-DD HH:MM[:SS]' в naive datetime."""
    if not value:
        return None
    text = str(value).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text[:19] if fmt.endswith("%S") else text[:16], fmt)
        except ValueError:
            continue
    return None
