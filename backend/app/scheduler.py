"""Планировщик: онлайн-цены раз в N секунд, история — раз в день в заданное время."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta

from .engine import Engine, local_now, used_sources

log = logging.getLogger("price_to_sfa")

HISTORY_TICK_SEC = 20
HISTORY_RETRY = timedelta(minutes=10)
META_HISTORY_DATE = "history_last_success_date"


class Scheduler:
    def __init__(self, engine: Engine):
        self.engine = engine
        self._tasks: list[asyncio.Task] = []
        self._history_retry_at: datetime | None = None
        self._history_dry_date: str | None = None  # чтобы в тестовом режиме не гонять историю каждые 20 с

    def start(self) -> None:
        self._tasks = [asyncio.create_task(self._online_loop(), name="online"),
                       asyncio.create_task(self._history_loop(), name="history")]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _online_loop(self) -> None:
        await asyncio.sleep(2)
        while True:
            interval = 60
            try:
                cfg = self.engine.config()
                interval = cfg.settings.online_interval_sec
                if cfg.settings.online_enabled and used_sources(cfg):
                    await self.engine.run("online", "schedule")
            except Exception:  # noqa: BLE001
                log.exception("Сбой онлайн-цикла")
            now = time.time()
            nxt = (now // interval + 1) * interval  # выравниваем по границе интервала
            self.engine.state["online"]["next_run_at"] = datetime.fromtimestamp(nxt).isoformat(sep=" ", timespec="seconds")
            await asyncio.sleep(max(1.0, nxt - now))

    async def _history_loop(self) -> None:
        await asyncio.sleep(5)
        while True:
            try:
                await self._history_tick()
            except Exception:  # noqa: BLE001
                log.exception("Сбой цикла истории")
            await asyncio.sleep(HISTORY_TICK_SEC)

    async def _history_tick(self) -> None:
        cfg = self.engine.config()
        s = cfg.settings
        st = self.engine.state["history"]
        now = local_now(s)
        today = now.date().isoformat()
        at = datetime.combine(now.date(), s.history_at())
        done_today = self.engine.store.meta_get(META_HISTORY_DATE) == today or (
            s.dry_run and self._history_dry_date == today)

        if not s.history_enabled or not s.history_market or not used_sources(cfg):
            st["next_run_at"] = None
            return
        st["next_run_at"] = (at + timedelta(days=1) if done_today else at).isoformat(sep=" ")
        if done_today or now < at:
            return
        if self._history_retry_at and now < self._history_retry_at:
            st["next_run_at"] = self._history_retry_at.isoformat(sep=" ")
            return

        res = await self.engine.run("history", "schedule")
        if res["status"] in ("ok", "warning"):
            self.engine.store.meta_set(META_HISTORY_DATE, today)
            self._history_retry_at = None
            st["next_run_at"] = (at + timedelta(days=1)).isoformat(sep=" ")
        elif res["status"] == "dry_run":
            self._history_dry_date = today
            st["next_run_at"] = (at + timedelta(days=1)).isoformat(sep=" ")
        else:
            self._history_retry_at = now + HISTORY_RETRY
            st["next_run_at"] = self._history_retry_at.isoformat(sep=" ")
