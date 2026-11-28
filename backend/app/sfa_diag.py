"""Диагностика подключения к SFA изнутри контейнера.

    docker exec price-to-sfa python -m app.sfa_diag

или кнопка «Диагностика» в настройках. Проверяет по шагам: имя в DNS, TCP-порт,
версию SQL Server и режим шифрования (пакет PRELOGIN протокола TDS), затем рукопожатие TLS
поверх TDS — с настройками OpenSSL по умолчанию и в режиме SFA_LEGACY_TLS=1.
Ничего не записывает и не логинится: до проверки учётки дело не доходит.
"""
from __future__ import annotations

import os
import re
import socket
import ssl
import struct
import sys

SQL_VERSIONS = {8: "2000", 9: "2005", 10: "2008", 11: "2012", 12: "2014", 13: "2016",
                14: "2017", 15: "2019", 16: "2022", 17: "2025"}
ENCRYPTION = {0: "выключено (шифруется только вход)", 1: "включено", 2: "не поддерживается",
              3: "обязательно"}
TIMEOUT = 10


def parse_server(conn_str: str) -> tuple[str, int | None, str | None]:
    """(хост, порт или None, именованный экземпляр или None) из строки подключения."""
    m = re.search(r"(?:^|;)\s*(?:server|data source|address|addr)\s*=\s*([^;]+)", conn_str or "", re.I)
    if not m:
        raise ValueError("В SFA_CONN_STR нет SERVER=")
    value = m.group(1).strip()
    value = re.sub(r"^(tcp|np|lpc):", "", value, flags=re.I)
    port = None
    if "," in value:
        value, p = value.rsplit(",", 1)
        port = int(p.strip())
    instance = None
    if "\\" in value:
        value, instance = value.split("\\", 1)
    return value.strip(), port, instance


def _packet(payload: bytes, ptype: int = 0x12) -> bytes:
    return struct.pack(">BBHHBB", ptype, 0x01, len(payload) + 8, 0, 1, 0) + payload


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionResetError("сервер закрыл соединение")
        buf += chunk
    return buf


def _recv_message(sock: socket.socket) -> bytes:
    """Сообщение TDS целиком (пакеты до флага EOM)."""
    data = b""
    while True:
        ptype, status, length, _, _, _ = struct.unpack(">BBHHBB", _recv_exact(sock, 8))
        data += _recv_exact(sock, length - 8)
        if status & 0x01:
            return data


def _prelogin() -> bytes:
    options = [(0x00, b"\x12\x00\x00\x00\x00\x00"),  # VERSION клиента (любая)
               (0x01, b"\x01")]                       # ENCRYPTION: ENCRYPT_ON
    head = 5 * len(options) + 1
    tokens, body = b"", b""
    for opt, data in options:
        tokens += struct.pack(">BHH", opt, head + len(body), len(data))
        body += data
    return _packet(tokens + b"\xff" + body)


def _parse_prelogin(data: bytes) -> dict:
    out: dict = {}
    i = 0
    while i < len(data) and data[i] != 0xFF:
        opt, off, ln = struct.unpack(">BHH", data[i:i + 5])
        val = data[off:off + ln]
        if opt == 0x00 and ln >= 4:
            out["version"] = (val[0], val[1], struct.unpack(">H", val[2:4])[0])
        elif opt == 0x01 and ln >= 1:
            out["encryption"] = val[0]
        i += 5
    return out


def _connect(host: str, port: int) -> socket.socket:
    sock = socket.create_connection((host, port), timeout=TIMEOUT)
    sock.sendall(_prelogin())
    return sock


def prelogin(host: str, port: int) -> dict:
    with _connect(host, port) as sock:
        return _parse_prelogin(_recv_message(sock))


def tls_probe(host: str, port: int, legacy: bool) -> str:
    """Рукопожатие TLS поверх TDS, как его делает драйвер. Возвращает «TLSv1.2 / шифр» или бросает исключение."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE           # как TrustServerCertificate=yes
    ctx.minimum_version = ssl.TLSVersion.MINIMUM_SUPPORTED
    ctx.set_ciphers("ALL:@SECLEVEL=0" if legacy else "DEFAULT")
    with _connect(host, port) as sock:
        _recv_message(sock)                    # ответ на PRELOGIN
        inc, out = ssl.MemoryBIO(), ssl.MemoryBIO()
        tls = ctx.wrap_bio(inc, out, server_hostname=host)
        while True:
            try:
                tls.do_handshake()
                break
            except ssl.SSLWantReadError:
                pending = out.read()
                if pending:
                    sock.sendall(_packet(pending))
                inc.write(_recv_message(sock))
        pending = out.read()
        if pending:
            sock.sendall(_packet(pending))
        return f"{tls.version()} / {tls.cipher()[0]}"


def _err(e: BaseException) -> str:
    if isinstance(e, (ConnectionResetError, BrokenPipeError)):
        return "сервер сбросил соединение — так выглядит ошибка драйвера 0x2746"
    if isinstance(e, socket.timeout):
        return "нет ответа (таймаут)"
    return f"{type(e).__name__}: {e}"


def run(conn_str: str | None) -> list[str]:
    lines: list[str] = []
    say = lines.append
    try:
        host, port, instance = parse_server(conn_str or "")
    except ValueError as e:
        return [f"✗ {e}"]
    if instance and port is None:
        say(f"Сервер {host}\\{instance}: именованный экземпляр без порта — порт ищется через SQL Browser (UDP 1434).")
        say("  Укажите порт явно: SERVER=" + host + ",<порт>. Узнать его можно у DBA или в SQL Server Configuration Manager.")
        return lines
    port = port or 1433
    say(f"Сервер: {host}, порт {port}" + (f" (экземпляр {instance})" if instance else ""))

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        addrs = sorted({i[4][0] for i in infos})
        say(f"✓ DNS: {host} → {', '.join(addrs)}")
        if "." not in host:
            say("  ! Короткое имя: для Kerberos нужен SPN по полному имени — лучше SERVER=<имя>.<домен>,1433")
    except socket.gaierror as e:
        say(f"✗ DNS: имя {host} не находится изнутри контейнера ({e}). Укажите полное имя или IP-адрес.")
        return lines

    try:
        info = prelogin(host, port)
        say(f"✓ TCP: порт {port} открыт, сервер отвечает по протоколу TDS")
    except Exception as e:  # noqa: BLE001
        say(f"✗ TCP/TDS: {_err(e)}")
        if isinstance(e, (ConnectionRefusedError, socket.timeout, OSError)):
            say("  Проверьте имя и порт; порт может быть закрыт файрволом для этого компьютера.")
        return lines

    v = info.get("version")
    if v:
        name = SQL_VERSIONS.get(v[0], "?")
        if v[0] == 10 and v[1] >= 50:
            name = "2008 R2"
        say(f"✓ SQL Server {v[0]}.{v[1]}.{v[2]} (SQL Server {name})")
    enc = info.get("encryption")
    if enc is not None:
        say(f"  Шифрование на сервере: {ENCRYPTION.get(enc, enc)}")

    results = {}
    for legacy, label in ((False, "настройки OpenSSL по умолчанию"), (True, "режим SFA_LEGACY_TLS=1")):
        try:
            results[legacy] = tls_probe(host, port, legacy)
            say(f"✓ TLS, {label}: {results[legacy]}")
        except Exception as e:  # noqa: BLE001
            results[legacy] = None
            say(f"✗ TLS, {label}: {_err(e)}")

    say("")
    if results[False]:
        say("Вывод: TLS работает с настройками по умолчанию — дело не в TLS.")
        say("  Если подключение всё равно падает, пришлите текст ошибки «Проверить SFA».")
    elif results[True]:
        say("Вывод: сервер принимает только старый TLS. Задайте SFA_LEGACY_TLS=1 в .env")
        say("  и перезапустите контейнер: docker compose up -d")
    else:
        say("Вывод: TLS не устанавливается ни в каком режиме. Возможно, сервер умеет только RC4")
        say("  (в OpenSSL 3 его нет) или соединение режется по дороге. Варианты: включить на сервере")
        say("  TLS 1.2 (обновления SQL Server и Windows) или запускать без Docker: run-local.ps1.")
    return lines


if __name__ == "__main__":
    print("\n".join(run(os.environ.get("SFA_CONN_STR"))))
    sys.exit(0)
