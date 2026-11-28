"""Конфигурация приложения: настройки + группы маппинга инструментов.

Вся конфигурация — один JSON-документ. Он хранится в SQLite и целиком
экспортируется/импортируется через UI. Секретов (строки подключения к SFA)
в нём нет — они приходят только из переменных окружения.
"""
from __future__ import annotations

import os
import re
from datetime import time
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator

DEFAULT_IRS_TENORS = ["1M", "2M", "3M", "6M", "1Y", "2Y", "3Y", "4Y", "5Y", "6Y", "7Y", "8Y", "9Y", "10Y"]
DEFAULT_CDS_TENORS = ["6M", "1Y", "2Y", "3Y", "4Y", "5Y"]

# Какие значения котировки можно отправлять как цену.
SWAP_FIELDS = ["model_mid_pct"]
CDS_FIELDS = ["par_spread_bp", "qs_bp"]  # + "puf_pct.<купон>", например "puf_pct.100"
_PUF_RE = re.compile(r"^puf_pct\.\d+$")
_TABLE_RE = re.compile(r"^[A-Za-z_][\w]*(\.[A-Za-z_][\w]*){0,2}$|^(\[[^\]]+\]\.){0,2}\[[^\]]+\]$")
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _tenor(v: str) -> str:
    return (v or "").strip().upper()


class Row(BaseModel):
    tenor: str = Field(description="Срок, как его публикует API (1M, 1Y, ...)")
    insid: str = Field(description="Имя инструмента в SFA")
    enabled: bool = True

    @field_validator("tenor")
    @classmethod
    def _norm_tenor(cls, v: str) -> str:
        return _tenor(v)

    @field_validator("insid")
    @classmethod
    def _norm_insid(cls, v: str) -> str:
        return " ".join((v or "").split())


class Group(BaseModel):
    id: str
    name: str = ""
    source: Literal["swaps", "cds"]
    code: str = Field(description="Код кривой (свопы) или контрольного лица (CDS)")
    root: str = ""
    field: str = "model_mid_pct"
    curr: str = "RUB"
    decimals: int = Field(4, ge=0, le=10)
    enabled: bool = True
    rows: list[Row] = []

    @field_validator("code", "curr", "name", "root", "field")
    @classmethod
    def _strip(cls, v: str) -> str:
        return (v or "").strip()


class Settings(BaseModel):
    curves_api_url: str = Field(default_factory=lambda: os.getenv(
        "CURVES_API_URL", "http://host.docker.internal:8090/api/curves/public"))
    credit_api_url: str = Field(default_factory=lambda: os.getenv(
        "CREDIT_API_URL", "http://host.docker.internal:8090/api/credit/public"))
    timezone: str = "Europe/Moscow"

    dry_run: bool = True  # пока включено — в SFA ничего не пишется
    sfa_table: str = "adm_custom.dbo.importprice_cfa"

    online_enabled: bool = True
    online_interval_sec: int = Field(60, ge=10, le=3600)
    online_market: str = "OTC"
    online_resend_daily: bool = True

    history_enabled: bool = True
    history_time: str = "19:00"
    history_days: int = Field(7, ge=1, le=60)
    history_market: str = ""
    history_send_stale: bool = False

    # напоминание о плановой смене пароля доменной учётки (Kerberos); 0 — не напоминать
    kerberos_password_days: int = Field(90, ge=0, le=3650)
    kerberos_warn_days: int = Field(7, ge=0, le=90)

    tenors_irs: list[str] = Field(default_factory=lambda: list(DEFAULT_IRS_TENORS))
    tenors_cds: list[str] = Field(default_factory=lambda: list(DEFAULT_CDS_TENORS))

    @field_validator("tenors_irs", "tenors_cds")
    @classmethod
    def _norm_tenors(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for t in v:
            t = _tenor(t)
            if t and t not in out:
                out.append(t)
        return out

    @field_validator("curves_api_url", "credit_api_url")
    @classmethod
    def _norm_url(cls, v: str) -> str:
        return (v or "").strip().rstrip("/")

    @field_validator("online_market", "history_market", "sfa_table", "history_time", "timezone")
    @classmethod
    def _strip(cls, v: str) -> str:
        return (v or "").strip()

    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def history_at(self) -> time:
        h, m = self.history_time.split(":")
        return time(int(h), int(m))


class Config(BaseModel):
    schema_version: int = 1
    settings: Settings = Field(default_factory=Settings)
    groups: list[Group] = []


def field_allowed(source: str, field: str) -> bool:
    if source == "swaps":
        return field in SWAP_FIELDS
    return field in CDS_FIELDS or bool(_PUF_RE.match(field))


def validate(cfg: Config) -> tuple[list[str], list[str]]:
    """Смысловая проверка. Возвращает (ошибки, предупреждения); ошибки блокируют сохранение."""
    errors: list[str] = []
    warnings: list[str] = []
    s = cfg.settings

    if not _TABLE_RE.match(s.sfa_table):
        errors.append(f"Недопустимое имя таблицы SFA: «{s.sfa_table}»")
    if not _TIME_RE.match(s.history_time):
        errors.append(f"Время запуска истории должно быть в формате ЧЧ:ММ, сейчас «{s.history_time}»")
    try:
        ZoneInfo(s.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        errors.append(f"Неизвестный часовой пояс: «{s.timezone}»")
    if not s.online_market:
        errors.append("Не указан рынок для онлайн-цен")
    if s.history_enabled and not s.history_market:
        warnings.append("Не указан рынок для исторических цен — ежедневная отправка истории не запустится")
    if s.history_market and s.history_market == s.online_market:
        warnings.append("Рынок истории совпадает с рынком онлайн-цен")

    seen_ids: set[str] = set()
    owner: dict[str, str] = {}
    for g in cfg.groups:
        label = g.name or g.code or g.id
        if g.id in seen_ids:
            errors.append(f"Повторяющийся id группы: {g.id}")
        seen_ids.add(g.id)
        if not g.code:
            errors.append(f"Группа «{label}»: не указан код кривой / контрольного лица")
        if not field_allowed(g.source, g.field):
            errors.append(f"Группа «{label}»: поле «{g.field}» не подходит для источника {g.source}")
        if not g.curr:
            errors.append(f"Группа «{label}»: не указана валюта")
        tenors: set[str] = set()
        for i, r in enumerate(g.rows, 1):
            if not r.tenor:
                errors.append(f"Группа «{label}», строка {i}: пустой срок")
            if not r.insid:
                errors.append(f"Группа «{label}», строка {i}: пустое имя инструмента")
            if r.tenor and r.tenor in tenors:
                errors.append(f"Группа «{label}»: срок {r.tenor} указан дважды")
            tenors.add(r.tenor)
            if g.enabled and r.enabled and r.insid:
                key = r.insid.upper()
                if key in owner:
                    errors.append(f"Инструмент «{r.insid}» замаплен дважды: в «{owner[key]}» и «{label}»")
                else:
                    owner[key] = label
        if g.enabled and not any(r.enabled for r in g.rows):
            warnings.append(f"Группа «{label}» включена, но в ней нет активных строк")
    return errors, warnings
