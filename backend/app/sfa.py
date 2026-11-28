"""Запись цен в промежуточную таблицу рядом с SFA (воркер Front Arena забирает их оттуда)."""
from __future__ import annotations

import re
from datetime import datetime

_SECRET_RE = re.compile(r"((?:PWD|Password)\s*=\s*)(\{[^}]*\}|[^;]*)", re.IGNORECASE)


def mask(conn_str: str | None) -> str | None:
    if not conn_str:
        return None
    return _SECRET_RE.sub(lambda m: m.group(1) + "***", conn_str)


class SfaWriter:
    """Обёртка над mssql_python. Каждая отправка — одна транзакция: либо все строки, либо ни одной."""

    def __init__(self, conn_str: str | None):
        self.conn_str = (conn_str or "").strip() or None

    @property
    def configured(self) -> bool:
        return self.conn_str is not None

    def _connect(self):
        if not self.conn_str:
            raise RuntimeError("Не задана строка подключения SFA_CONN_STR")
        import mssql_python  # импорт здесь: в тестовом режиме драйвер не нужен

        return mssql_python.connect(self.conn_str)

    def write(self, table: str, rows: list[tuple[datetime, float, str, str, str]]) -> int:
        """rows: (day, price, insid, market, curr). Блокирующий вызов — запускать в потоке."""
        if not rows:
            return 0
        sql = f"INSERT INTO {table} (day, price, insid, market, curr) VALUES (?, ?, ?, ?, ?)"
        conn = self._connect()
        try:
            cur = conn.cursor()
            for r in rows:
                cur.execute(sql, r)
            conn.commit()
            return len(rows)
        except BaseException:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def test(self, table: str) -> str:
        """Проверяет подключение и наличие таблицы с нужными колонками, ничего не записывая."""
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute("SELECT @@SERVERNAME, DB_NAME(), SUSER_SNAME()")
            server, db, user = cur.fetchone()
            cur.execute(f"SELECT TOP 0 day, price, insid, market, curr FROM {table}")
            cur.fetchall()
            return f"OK: сервер {server}, база {db}, пользователь {user}; таблица {table} доступна"
        finally:
            conn.close()
