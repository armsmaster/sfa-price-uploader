"""Ядро: строит цены по маппингу, сверяет с памятью отправок и пишет новое в SFA."""
from __future__ import annotations

import asyncio
import logging
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from typing import Any

import httpx

from .config import Config, Settings
from .sfa import SfaWriter
from .sources import TIMEOUT, Snapshot, fetch_snapshot
from .store import Store

log = logging.getLogger("price_to_sfa")

ONLINE_KEY = "ONLINE"
SEND_STATUSES = {"new", "changed", "new_day"}
STATUS_TITLES = {
    "new": "новая",
    "changed": "изменилась",
    "new_day": "новый день",
    "duplicate": "уже отправлена",
    "stale": "кривая за дату не строилась",
    "no_tenor": "нет срока в API",
    "no_curve": "нет кривой в API",
    "no_field": "нет поля в котировке",
    "api_error": "ошибка API",
}


@dataclass
class Candidate:
    mode: str
    group_id: str
    group_name: str
    source: str
    code: str
    tenor: str
    insid: str
    curr: str
    market: str
    day: datetime
    day_key: str
    decimals: int
    price: float | None = None
    raw: float | None = None
    as_of_date: str | None = None
    published_at: str | None = None
    stale: bool = False
    excluded: bool = False
    status: str = ""
    prev_price: float | None = None
    prev_sent_at: str | None = None
    note: str | None = None

    @property
    def send(self) -> bool:
        return self.status in SEND_STATUSES

    @property
    def source_ref(self) -> str:
        return f"{self.source}:{self.code}@{self.as_of_date}"

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["day"] = self.day.isoformat(sep=" ")
        d["send"] = self.send
        d["status_title"] = STATUS_TITLES.get(self.status, self.status)
        return d


def local_now(settings: Settings) -> datetime:
    """Текущее время в часовом поясе настроек, без tzinfo (так оно уходит в SFA)."""
    return datetime.now(settings.tz()).replace(tzinfo=None, microsecond=0)


def history_dates(today: date, days: int) -> list[date]:
    return [today - timedelta(days=i) for i in range(days - 1, -1, -1)]


def used_sources(cfg: Config) -> tuple[str, ...]:
    return tuple(sorted({g.source for g in cfg.groups if g.enabled and any(r.enabled for r in g.rows)}))


def build_candidates(cfg: Config, snap: Snapshot, *, mode: str, day: datetime, day_key: str,
                     market: str) -> list[Candidate]:
    s = cfg.settings
    out: list[Candidate] = []
    for g in cfg.groups:
        if not g.enabled:
            continue
        curve = snap.get(g.source, g.code)
        api_err = snap.errors.get(g.source)
        for r in g.rows:
            if not r.enabled:
                continue
            c = Candidate(mode=mode, group_id=g.id, group_name=g.name or g.code, source=g.source, code=g.code,
                          tenor=r.tenor, insid=r.insid, curr=g.curr, market=market, day=day,
                          day_key=day_key, decimals=g.decimals)
            out.append(c)
            if api_err:
                c.status, c.note = "api_error", api_err
                continue
            if curve is None:
                c.status = "no_curve"
                continue
            c.as_of_date, c.published_at, c.stale = curve.as_of_date, curve.published_at, curve.stale
            q = curve.quotes.get(r.tenor)
            if q is None:
                c.status = "no_tenor"
                continue
            v = q.values.get(g.field)
            if v is None:
                c.status = "no_field"
                continue
            c.raw, c.price, c.excluded = v, round(v, g.decimals), q.excluded
            if mode == "history":
                stale = curve.stale or curve.as_of_date != day_key
                c.stale = stale
                if stale:
                    if s.history_send_stale:
                        c.note = f"кривая от {curve.as_of_date}, цена перенесена на {day_key}"
                    else:
                        c.status = "stale"
                        c.note = f"последняя кривая — от {curve.as_of_date}"
    return out


def decide(cands: list[Candidate], store: Store, settings: Settings, today: date) -> None:
    """Сверяет кандидатов с памятью отправок и проставляет статус."""
    pending = [c for c in cands if not c.status and c.price is not None]
    state = store.get_state((c.insid, c.market, c.day_key) for c in pending)
    today_iso = today.isoformat()
    for c in pending:
        prev = state.get((c.insid, c.market, c.day_key))
        if prev is None:
            c.status = "new"
            continue
        c.prev_price, c.prev_sent_at = prev.price, prev.sent_at
        if round(prev.price, c.decimals) != c.price:
            c.status = "changed"
        elif c.mode == "online" and settings.online_resend_daily and prev.sent_at[:10] < today_iso:
            c.status = "new_day"
        else:
            c.status = "duplicate"


class Engine:
    def __init__(self, store: Store, writer: SfaWriter):
        self.store = store
        self.writer = writer
        self.lock = asyncio.Lock()
        self.state: dict[str, dict[str, Any]] = {
            "online": {"last": None, "next_run_at": None, "running": False},
            "history": {"last": None, "next_run_at": None, "running": False},
        }

    def config(self) -> Config:
        body, _ = self.store.get_config()
        return Config.model_validate(body or {})

    # ---- сбор кандидатов ----------------------------------------------------
    async def collect(self, mode: str, cfg: Config) -> tuple[list[Candidate], dict[str, str], dict[str, Any]]:
        s = cfg.settings
        now = local_now(s)
        sources = used_sources(cfg)
        info: dict[str, Any] = {"now": now.isoformat(sep=" ")}
        if not sources:
            return [], {}, info
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            if mode == "online":
                snap = await fetch_snapshot(s, None, sources, client)
                cands = build_candidates(cfg, snap, mode="online", day=now, day_key=ONLINE_KEY,
                                         market=s.online_market)
                errors = dict(snap.errors)
            else:
                dates = history_dates(now.date(), s.history_days)
                info["dates"] = [d.isoformat() for d in dates]
                snaps = await asyncio.gather(*(fetch_snapshot(s, d, sources, client) for d in dates))
                cands, errors = [], {}
                for d, snap in zip(dates, snaps):
                    cands += build_candidates(cfg, snap, mode="history", day=datetime(d.year, d.month, d.day),
                                              day_key=d.isoformat(), market=s.history_market)
                    for src, e in snap.errors.items():
                        errors.setdefault(src, f"{d.isoformat()}: {e}")
        decide(cands, self.store, s, now.date())
        return cands, errors, info

    async def preview(self, mode: str) -> dict[str, Any]:
        cfg = self.config()
        cands, errors, info = await self.collect(mode, cfg)
        return {
            "mode": mode,
            "dry_run": cfg.settings.dry_run,
            "market": cfg.settings.online_market if mode == "online" else cfg.settings.history_market,
            "counts": dict(Counter(c.status for c in cands)),
            "to_send": sum(c.send for c in cands),
            "api_errors": errors,
            "candidates": [c.to_dict() for c in cands],
            **info,
        }

    # ---- запуск -------------------------------------------------------------
    async def run(self, mode: str, trigger: str = "schedule") -> dict[str, Any]:
        async with self.lock:
            self.state[mode]["running"] = True
            try:
                return await self._run(mode, trigger)
            finally:
                self.state[mode]["running"] = False

    async def _run(self, mode: str, trigger: str) -> dict[str, Any]:
        cfg = self.config()
        s = cfg.settings
        started = local_now(s)
        cands: list[Candidate] = []
        errors: dict[str, str] = {}
        sent = 0
        run_id: int | None = None
        try:
            cands, errors, _ = await self.collect(mode, cfg)
            to_send = [c for c in cands if c.send]
            if mode == "history" and not s.history_market:
                status, message = "error", "Не указан рынок для исторических цен — отправка истории пропущена"
            elif not to_send:
                status = "error" if errors and not any(c.price is not None for c in cands) else "ok"
                message = "Новых цен нет" if status == "ok" else "API недоступны"
            elif s.dry_run:
                status, message = "dry_run", f"Тестовый режим: к отправке {len(to_send)}, в SFA ничего не записано"
            else:
                run_id = self.store.add_run(mode, trigger, started.isoformat(sep=" "), "running",
                                            len(cands), len(to_send), 0, None)
                rows = [(c.day, c.price, c.insid, c.market, c.curr) for c in to_send]
                await asyncio.to_thread(self.writer.write, s.sfa_table, rows)  # type: ignore[arg-type]
                self.store.record_sends(run_id, mode, [
                    {"insid": c.insid, "market": c.market, "day_key": c.day_key, "price": c.price,
                     "day": c.day.isoformat(sep=" "), "curr": c.curr, "status": c.status,
                     "prev_price": c.prev_price, "source": c.source_ref} for c in to_send
                ], sent_at=local_now(s).isoformat(sep=" "))
                sent = len(to_send)
                status, message = "ok", f"Отправлено в SFA: {sent}"
            if errors and status in ("ok", "dry_run"):
                status = "warning" if status == "ok" else status
                message += ". Ошибки API: " + "; ".join(f"{k}: {v}" for k, v in errors.items())
        except Exception as e:  # noqa: BLE001 — любая ошибка должна попасть в журнал, а не уронить планировщик
            log.exception("Ошибка запуска %s", mode)
            status, message = "error", f"{type(e).__name__}: {e}"

        finished = local_now(s)
        counts = dict(Counter(c.status for c in cands))
        to_send_n = sum(c.send for c in cands)
        if run_id is not None:
            self.store.update_run(run_id, status=status, sent=sent, message=message,
                                  finished_at=finished.isoformat(sep=" "))
        elif self._should_log(mode, trigger, status, message):
            run_id = self.store.add_run(mode, trigger, started.isoformat(sep=" "), status, len(cands),
                                        to_send_n, sent, message, finished.isoformat(sep=" "))
        summary = {
            "mode": mode, "trigger": trigger, "status": status, "message": message, "run_id": run_id,
            "started_at": started.isoformat(sep=" "), "finished_at": finished.isoformat(sep=" "),
            "candidates": len(cands), "to_send": to_send_n, "sent": sent, "counts": counts,
            "api_errors": errors,
        }
        self.state[mode]["last"] = summary
        if status == "error":
            log.warning("%s: %s", mode, message)
        elif sent:
            log.info("%s: %s", mode, message)
        return summary

    def _should_log(self, mode: str, trigger: str, status: str, message: str) -> bool:
        """Каждую минуту писать «новых цен нет» в журнал незачем: пишем ручные запуски, историю и ошибки."""
        if trigger == "manual" or mode == "history":
            return True
        if status != "error":
            return False
        last = self.store.last_run(mode)
        if last and last["status"] == "error" and last["message"] == message:
            try:
                age = datetime.fromisoformat(last["started_at"])
                return local_now(self.config().settings) - age > timedelta(minutes=15)
            except ValueError:
                return True
        return True
