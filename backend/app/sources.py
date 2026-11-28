"""Клиенты открытых API модельных цен: процентные свопы и CDS."""
from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import httpx

from .config import Settings

TIMEOUT = httpx.Timeout(20.0, connect=5.0)


def api_uses_proxy() -> bool:
    """API цен — внутренние адреса, поэтому HTTP(S)_PROXY из окружения по умолчанию игнорируем:
    Docker Desktop подставляет в контейнеры свой прокси, и запросы к соседнему компьютеру
    ушли бы в корпоративный прокси. API_USE_PROXY=1 — ходить через прокси (с учётом NO_PROXY)."""
    return (os.environ.get("API_USE_PROXY") or "").strip().lower() in ("1", "true", "yes")


def make_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=TIMEOUT, trust_env=api_uses_proxy())


@dataclass
class Quote:
    tenor: str
    maturity: str | None
    values: dict[str, float]
    excluded: bool = False


@dataclass
class Curve:
    source: str              # swaps | cds
    code: str                # код кривой / контрольного лица
    name: str
    currency: str | None
    as_of_date: str          # дата кривой YYYY-MM-DD
    requested_date: str | None
    stale: bool
    kind: str | None
    published_at: str | None
    quotes: dict[str, Quote] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source, "code": self.code, "name": self.name, "currency": self.currency,
            "as_of_date": self.as_of_date, "requested_date": self.requested_date, "stale": self.stale,
            "published_at": self.published_at,
            "tenors": list(self.quotes.keys()),
            "quotes": {t: {"maturity": q.maturity, "values": q.values, "excluded": q.excluded}
                       for t, q in self.quotes.items()},
        }


def _parse_swaps(items: list[dict]) -> list[Curve]:
    out = []
    for c in items:
        quotes = {}
        for q in c.get("quotes") or []:
            t = str(q["tenor"]).strip().upper()
            quotes[t] = Quote(t, q.get("maturity"), {"model_mid_pct": float(q["model_mid_pct"])})
        out.append(Curve("swaps", c["curve"], c.get("name", ""), c.get("currency"), c["as_of_date"],
                         c.get("requested_date"), bool(c.get("stale")), c.get("kind"),
                         c.get("published_at"), quotes))
    return out


def _parse_cds(items: list[dict]) -> list[Curve]:
    out = []
    for c in items:
        quotes = {}
        for q in c.get("quotes") or []:
            t = str(q["tenor"]).strip().upper()
            values = {"par_spread_bp": float(q["par_spread_bp"]), "qs_bp": float(q["qs_bp"])}
            for coupon, v in (q.get("puf_pct") or {}).items():
                values[f"puf_pct.{coupon}"] = float(v)
            quotes[t] = Quote(t, q.get("maturity"), values, bool(q.get("excluded")))
        out.append(Curve("cds", c["entity"], c.get("name", ""), None, c["as_of_date"],
                         c.get("requested_date"), bool(c.get("stale")), c.get("kind"),
                         c.get("published_at"), quotes))
    return out


async def _get(client: httpx.AsyncClient, url: str, params: dict) -> list[dict]:
    r = await client.get(url, params=params)
    r.raise_for_status()
    data = r.json()
    if not isinstance(data, list):
        raise ValueError(f"Неожиданный ответ {url}: ожидался список")
    return data


def _err(e: Exception) -> str:
    if isinstance(e, httpx.HTTPStatusError):
        return f"HTTP {e.response.status_code}: {e.response.text[:200]}"
    if isinstance(e, httpx.RequestError):
        msg = f"{type(e).__name__}: {e} ({e.request.url})"
        low = str(e).lower()
        if any(x in low for x in ("no address associated", "name or service not known",
                                  "temporary failure in name resolution", "nodename nor servname")):
            msg += (" — это имя не находится в DNS изнутри контейнера. Если API работает на этом же "
                    "компьютере, укажите адрес http://host.docker.internal:<порт>/...")
        return msg
    return f"{type(e).__name__}: {e}"


class Snapshot:
    """Результат одного опроса обоих API (онлайн или за дату)."""

    def __init__(self, requested_date: date | None):
        self.requested_date = requested_date
        self.curves: dict[tuple[str, str], Curve] = {}
        self.errors: dict[str, str] = {}

    def get(self, source: str, code: str) -> Curve | None:
        c = self.curves.get((source, code))
        if c is None:  # коды сравниваем без учёта регистра
            for (s, k), v in self.curves.items():
                if s == source and k.upper() == code.upper():
                    return v
        return c


async def fetch_snapshot(settings: Settings, on_date: date | None = None,
                         sources: tuple[str, ...] = ("swaps", "cds"),
                         client: httpx.AsyncClient | None = None) -> Snapshot:
    snap = Snapshot(on_date)
    params = {"date": on_date.isoformat()} if on_date else {}
    own = client is None
    client = client or make_client()
    try:
        jobs = {}
        if "swaps" in sources:
            jobs["swaps"] = _get(client, f"{settings.curves_api_url}/v1/swaps", params)
        if "cds" in sources:
            jobs["cds"] = _get(client, f"{settings.credit_api_url}/v1/cds", params)
        results = await asyncio.gather(*jobs.values(), return_exceptions=True)
        for src, res in zip(jobs.keys(), results):
            if isinstance(res, BaseException):
                snap.errors[src] = _err(res)  # type: ignore[arg-type]
                continue
            try:
                curves = _parse_swaps(res) if src == "swaps" else _parse_cds(res)
            except (KeyError, TypeError, ValueError) as e:
                snap.errors[src] = f"Не удалось разобрать ответ: {_err(e)}"
                continue
            for c in curves:
                snap.curves[(src, c.code)] = c
    finally:
        if own:
            await client.aclose()
    return snap
