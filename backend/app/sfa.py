"""Запись цен в промежуточную таблицу рядом с SFA (воркер Front Arena забирает их оттуда)."""
from __future__ import annotations

import os
import re
from datetime import datetime

LEGACY_TLS_CONF = "openssl-legacy-tls.cnf"

_SECRET_RE = re.compile(r"((?:PWD|Password)\s*=\s*)(\{[^}]*\}|[^;]*)", re.IGNORECASE)


def mask(conn_str: str | None) -> str | None:
    if not conn_str:
        return None
    return _SECRET_RE.sub(lambda m: m.group(1) + "***", conn_str)


def legacy_tls() -> bool:
    """Включён ли режим старого TLS (SFA_LEGACY_TLS=1 → OPENSSL_CONF на наш файл)."""
    return os.environ.get("OPENSSL_CONF", "").endswith(LEGACY_TLS_CONF)


def explain(error: str) -> str | None:
    """Подсказка, что делать, по тексту ошибки драйвера; None — подсказки нет."""
    e = (error or "").lower()
    if "0x2746" in e or "connection reset" in e:
        if legacy_tls():
            return ("Сервер сбрасывает соединение даже с разрешённым старым TLS. Нажмите «Диагностика» "
                    "в настройках и пришлите результат.")
        return ("Сервер сбросил соединение при установке TLS. Обычно так ведёт себя старый SQL Server "
                "со старыми протоколами или шифрами. Нажмите «Диагностика» в настройках — она покажет версию "
                "сервера и поможет ли SFA_LEGACY_TLS=1 в .env.")
    if "server not found in kerberos database" in e:
        return ("Для этого имени сервера в домене нет SPN. Укажите в SERVER= полное имя сервера "
                "(например, sfa1.corp.example.ru,1433).")
    if "untrusted domain" in e:
        return ("SQL Server не принял доменный вход. Проверьте, что в SERVER= полное имя сервера "
                "и что у учётки есть доступ к базе.")
    if "login failed" in e:
        return "SQL Server отклонил вход: у учётки нет доступа к серверу или базе — нужен доступ от DBA."
    if any(x in e for x in ("0x2af9", "0x2afa", "0x274c", "0x274d", "login timeout expired")):
        return ("Сервер не отвечает. Проверьте имя и порт в SERVER=. Имя должно находиться в DNS изнутри "
                "контейнера: надёжнее полное имя (sfa1.corp.example.ru,1433).")
    return None


def describe(exc: BaseException) -> str:
    msg = f"{type(exc).__name__}: {exc}"
    hint = explain(msg)
    return f"{msg}\n→ {hint}" if hint else msg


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
