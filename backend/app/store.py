"""Локальное хранилище (SQLite): конфигурация, память отправок, журнал запусков."""
from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS config (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    rev         INTEGER NOT NULL,
    body        TEXT    NOT NULL,
    updated_at  TEXT    NOT NULL
);
-- Последнее отправленное значение по ключу (инструмент, рынок, дата).
-- Для онлайн-цен day_key = 'ONLINE', для истории — дата 'YYYY-MM-DD'.
CREATE TABLE IF NOT EXISTS sent_state (
    insid    TEXT NOT NULL,
    market   TEXT NOT NULL,
    day_key  TEXT NOT NULL,
    mode     TEXT NOT NULL,
    price    REAL NOT NULL,
    day      TEXT NOT NULL,
    sent_at  TEXT NOT NULL,
    PRIMARY KEY (insid, market, day_key)
);
CREATE TABLE IF NOT EXISTS runs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    mode         TEXT NOT NULL,
    trigger      TEXT NOT NULL,
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    status       TEXT NOT NULL,
    candidates   INTEGER DEFAULT 0,
    to_send      INTEGER DEFAULT 0,
    sent         INTEGER DEFAULT 0,
    message      TEXT
);
CREATE TABLE IF NOT EXISTS send_log (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id   INTEGER,
    mode     TEXT NOT NULL,
    reason   TEXT NOT NULL,
    day      TEXT NOT NULL,
    insid    TEXT NOT NULL,
    market   TEXT NOT NULL,
    curr     TEXT NOT NULL,
    price    REAL NOT NULL,
    prev_price REAL,
    source   TEXT,
    sent_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_send_log_insid ON send_log (insid);
CREATE INDEX IF NOT EXISTS ix_send_log_sent_at ON send_log (sent_at);
CREATE INDEX IF NOT EXISTS ix_runs_started ON runs (started_at);
CREATE TABLE IF NOT EXISTS meta (
    key    TEXT PRIMARY KEY,
    value  TEXT
);
"""


class ConfigConflict(Exception):
    pass


@dataclass
class SentState:
    price: float
    day: str
    sent_at: str


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _q(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, tuple(params)).fetchall()

    # ---- config -------------------------------------------------------------
    def get_config(self) -> tuple[dict | None, int]:
        rows = self._q("SELECT rev, body FROM config WHERE id = 1")
        if not rows:
            return None, 0
        return json.loads(rows[0]["body"]), rows[0]["rev"]

    def save_config(self, body: dict, expected_rev: int | None) -> int:
        """Сохраняет конфиг. expected_rev=None — без проверки версии (импорт, первичная инициализация)."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute("SELECT rev FROM config WHERE id = 1").fetchone()
                cur = row["rev"] if row else 0
                if expected_rev is not None and expected_rev != cur:
                    raise ConfigConflict(f"Конфигурация уже изменена (версия {cur}, у вас {expected_rev})")
                new = cur + 1
                self._db.execute(
                    "INSERT INTO config (id, rev, body, updated_at) VALUES (1, ?, ?, ?) "
                    "ON CONFLICT(id) DO UPDATE SET rev = excluded.rev, body = excluded.body, "
                    "updated_at = excluded.updated_at",
                    (new, json.dumps(body, ensure_ascii=False), _now()),
                )
                self._db.execute("COMMIT")
                return new
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    # ---- память отправок ----------------------------------------------------
    def get_state(self, keys: Iterable[tuple[str, str, str]]) -> dict[tuple[str, str, str], SentState]:
        wanted = set(keys)
        if not wanted:
            return {}
        out: dict[tuple[str, str, str], SentState] = {}
        markets = {k[1] for k in wanted}
        day_keys = {k[2] for k in wanted}
        ph_m = ",".join("?" * len(markets))
        ph_d = ",".join("?" * len(day_keys))
        rows = self._q(
            f"SELECT insid, market, day_key, price, day, sent_at FROM sent_state "
            f"WHERE market IN ({ph_m}) AND day_key IN ({ph_d})",
            [*markets, *day_keys],
        )
        for r in rows:
            k = (r["insid"], r["market"], r["day_key"])
            if k in wanted:
                out[k] = SentState(r["price"], r["day"], r["sent_at"])
        return out

    def record_sends(self, run_id: int | None, mode: str, items: list[dict], sent_at: str | None = None) -> None:
        """Атомарно: запоминает отправленное и пишет в журнал. Вызывать только после commit в SFA."""
        now = sent_at or _now()
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                for it in items:
                    self._db.execute(
                        "INSERT INTO sent_state (insid, market, day_key, mode, price, day, sent_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(insid, market, day_key) DO UPDATE SET "
                        "mode = excluded.mode, price = excluded.price, day = excluded.day, sent_at = excluded.sent_at",
                        (it["insid"], it["market"], it["day_key"], mode, it["price"], it["day"], now),
                    )
                    self._db.execute(
                        "INSERT INTO send_log (run_id, mode, reason, day, insid, market, curr, price, prev_price, source, sent_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (run_id, mode, it["status"], it["day"], it["insid"], it["market"], it["curr"],
                         it["price"], it.get("prev_price"), it.get("source"), now),
                    )
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def list_state(self, mode: str | None = None, insid: str | None = None, limit: int = 500) -> list[dict]:
        sql = "SELECT * FROM sent_state WHERE 1=1"
        params: list[Any] = []
        if mode:
            sql += " AND mode = ?"
            params.append(mode)
        if insid:
            sql += " AND insid LIKE ?"
            params.append(f"%{insid}%")
        sql += " ORDER BY sent_at DESC, insid LIMIT ?"
        params.append(limit)
        return [dict(r) for r in self._q(sql, params)]

    def reset_state(self, mode: str | None = None, insid: str | None = None) -> int:
        sql = "DELETE FROM sent_state WHERE 1=1"
        params: list[Any] = []
        if mode:
            sql += " AND mode = ?"
            params.append(mode)
        if insid:
            sql += " AND insid = ?"
            params.append(insid)
        with self._lock:
            return self._db.execute(sql, params).rowcount

    # ---- журнал запусков ----------------------------------------------------
    def add_run(self, mode: str, trigger: str, started_at: str, status: str, candidates: int,
                to_send: int, sent: int, message: str | None, finished_at: str | None = None) -> int:
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO runs (mode, trigger, started_at, finished_at, status, candidates, to_send, sent, message) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (mode, trigger, started_at, finished_at or _now(), status, candidates, to_send, sent, message),
            )
            return int(cur.lastrowid)

    def update_run(self, run_id: int, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self._lock:
            self._db.execute(f"UPDATE runs SET {cols} WHERE id = ?", (*fields.values(), run_id))

    def last_run(self, mode: str) -> dict | None:
        rows = self._q("SELECT * FROM runs WHERE mode = ? ORDER BY id DESC LIMIT 1", (mode,))
        return dict(rows[0]) if rows else None

    def list_runs(self, mode: str | None = None, limit: int = 100) -> list[dict]:
        sql = "SELECT * FROM runs"
        params: list[Any] = []
        if mode:
            sql += " WHERE mode = ?"
            params.append(mode)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        return [dict(r) for r in self._q(sql, params)]

    def list_sends(self, mode: str | None = None, insid: str | None = None,
                   run_id: int | None = None, limit: int = 300) -> list[dict]:
        sql = "SELECT * FROM send_log WHERE 1=1"
        params: list[Any] = []
        if mode:
            sql += " AND mode = ?"
            params.append(mode)
        if insid:
            sql += " AND insid LIKE ?"
            params.append(f"%{insid}%")
        if run_id:
            sql += " AND run_id = ?"
            params.append(run_id)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        return [dict(r) for r in self._q(sql, params)]

    def purge(self, keep_days: int = 120) -> None:
        cutoff = (datetime.now() - timedelta(days=keep_days)).isoformat(timespec="seconds")
        with self._lock:
            self._db.execute("DELETE FROM send_log WHERE sent_at < ?", (cutoff,))
            self._db.execute("DELETE FROM runs WHERE started_at < ?", (cutoff,))
            # история старше окна больше не понадобится для сверки
            self._db.execute("DELETE FROM sent_state WHERE mode = 'history' AND sent_at < ?", (cutoff,))

    # ---- meta ---------------------------------------------------------------
    def meta_get(self, key: str) -> str | None:
        rows = self._q("SELECT value FROM meta WHERE key = ?", (key,))
        return rows[0]["value"] if rows else None

    def meta_set(self, key: str, value: str) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
