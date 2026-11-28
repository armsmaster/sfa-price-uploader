"""Kerberos для доменной авторизации в SFA из Linux-контейнера.

Контейнер не состоит в домене, поэтому билет он получает сам: `kinit` по keytab-файлу
доменной учётки, и дальше регулярно обновляет его. Драйвер mssql-python с
`Trusted_Connection=yes` берёт билет из того же кэша (KRB5CCNAME) — так же, как
Windows отдаёт билет вошедшего пользователя.

Включается переменной KRB5_PRINCIPAL. На Windows не нужен: там работает SSPI.

Создать keytab (пароль спросит, в файл попадёт только ключ):
    docker compose run --rm price-to-sfa python -m app.kerberos make-keytab svc_price@CORP.EXAMPLE.RU
"""
from __future__ import annotations

import asyncio
import getpass
import logging
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

log = logging.getLogger("price_to_sfa")

KRB_DIR = Path(os.getenv("KRB5_DIR", "/kerberos"))
DEFAULT_KEYTAB = KRB_DIR / "sfa.keytab"
GENERATED_CONF = Path("/tmp/krb5.conf")
DEFAULT_CCACHE = "FILE:/tmp/krb5cc_price_to_sfa"
ENCTYPES = ("aes256-cts-hmac-sha1-96", "aes128-cts-hmac-sha1-96")


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def realm_of(principal: str) -> str:
    return principal.rsplit("@", 1)[1].upper() if "@" in principal else ""


def render_krb5_conf(realm: str, kdcs: list[str]) -> str:
    """Минимальный krb5.conf для AD. Без KDC — контроллеры ищутся через DNS (SRV-записи домена)."""
    lines = [
        "[libdefaults]",
        f"    default_realm = {realm}",
        "    dns_lookup_realm = false",
        f"    dns_lookup_kdc = {'false' if kdcs else 'true'}",
        "    rdns = false",
        "    forwardable = true",
        "    ticket_lifetime = 10h",
        "    renew_lifetime = 7d",
        # билеты AD с PAC крупные, по UDP через NAT Docker они теряются
        "    udp_preference_limit = 0",
        "",
    ]
    if kdcs:
        lines += ["[realms]", f"    {realm} = {{"]
        lines += [f"        kdc = {k}" for k in kdcs]
        lines += ["    }", ""]
    domain = realm.lower()
    lines += ["[domain_realm]", f"    .{domain} = {realm}", f"    {domain} = {realm}", ""]
    return "\n".join(lines)


class Kerberos:
    def __init__(self) -> None:
        self.principal = _env("KRB5_PRINCIPAL") or None
        self.keytab = Path(_env("KRB5_KEYTAB") or DEFAULT_KEYTAB)
        self.refresh_min = max(5, int(_env("KRB5_REFRESH_MIN", "60") or 60))
        self.config_source: str | None = None
        self.last_ok_at: str | None = None
        self.last_error: str | None = None
        self.tickets: list[str] = []

    @property
    def enabled(self) -> bool:
        return self.principal is not None

    def setup(self) -> None:
        """Готовит окружение процесса: кэш билетов и krb5.conf. Вызывать до первого подключения к SFA."""
        os.environ.setdefault("KRB5CCNAME", DEFAULT_CCACHE)
        if os.environ.get("KRB5_CONFIG"):
            self.config_source = f"KRB5_CONFIG={os.environ['KRB5_CONFIG']}"
        elif (KRB_DIR / "krb5.conf").is_file():
            os.environ["KRB5_CONFIG"] = str(KRB_DIR / "krb5.conf")
            self.config_source = str(KRB_DIR / "krb5.conf")
        else:
            realm = _env("KRB5_REALM") or realm_of(self.principal or "")
            if not realm:
                raise RuntimeError("Не удалось определить домен: укажите KRB5_PRINCIPAL как user@DOMAIN или KRB5_REALM")
            kdcs = _env("KRB5_KDC").replace(",", " ").split()
            GENERATED_CONF.write_text(render_krb5_conf(realm, kdcs), encoding="utf-8")
            os.environ["KRB5_CONFIG"] = str(GENERATED_CONF)
            self.config_source = f"сгенерирован: {realm}, KDC: {' '.join(kdcs) or 'из DNS'}"

    def kinit(self) -> bool:
        if not self.enabled:
            return False
        if not self.keytab.is_file():
            self.last_error = f"Нет keytab-файла {self.keytab}"
            log.error("Kerberos: %s", self.last_error)
            return False
        try:
            r = subprocess.run(["kinit", "-k", "-t", str(self.keytab), self.principal],
                               capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as e:
            self.last_error = f"kinit: {type(e).__name__}: {e}"
            log.error("Kerberos: %s", self.last_error)
            return False
        if r.returncode != 0:
            self.last_error = (r.stderr or r.stdout).strip() or f"kinit вернул {r.returncode}"
            log.error("Kerberos: %s", self.last_error)
            return False
        self.last_ok_at = datetime.now().isoformat(sep=" ", timespec="seconds")
        self.last_error = None
        self.tickets = self.klist()
        log.info("Kerberos: получен билет для %s", self.principal)
        return True

    def klist(self) -> list[str]:
        try:
            r = subprocess.run(["klist"], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return []
        return [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]

    def has_ticket(self) -> bool:
        try:
            return subprocess.run(["klist", "-s"], timeout=10).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def status(self) -> dict | None:
        if not self.enabled:
            return None
        return {
            "principal": self.principal,
            "keytab": str(self.keytab),
            "keytab_found": self.keytab.is_file(),
            "config": self.config_source,
            "ticket": self.has_ticket(),
            "last_ok_at": self.last_ok_at,
            "last_error": self.last_error,
            "tickets": self.tickets,
            "refresh_min": self.refresh_min,
        }

    async def loop(self, first_ok: bool) -> None:
        """Обновляет билет из keytab раз в KRB5_REFRESH_MIN минут (билет AD живёт ~10 ч); при ошибке — раз в минуту.

        Первый kinit делается при старте приложения, его результат — first_ok."""
        ok = first_ok
        while True:
            await asyncio.sleep(self.refresh_min * 60 if ok else 60)
            ok = await asyncio.to_thread(self.kinit)


# ---- CLI: python -m app.kerberos ... -------------------------------------------
def _make_keytab(principal: str, path: Path, kvno: int, fetch_salt: bool, rc4: bool) -> int:
    if "@" not in principal:
        print("Укажите учётку полностью: user@DOMAIN.RU (домен — заглавными)", file=sys.stderr)
        return 2
    os.environ["KRB5_PRINCIPAL"] = principal
    os.environ["KRB5_KEYTAB"] = str(path)
    krb = Kerberos()
    krb.setup()
    password = getpass.getpass(f"Пароль {principal}: ")
    if not password:
        print("Пустой пароль", file=sys.stderr)
        return 2
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    script = []
    for e in ENCTYPES:
        script += [f"addent -password -p {principal} -k {kvno} -e {e}{' -f' if fetch_salt else ''}", password]
    if rc4:  # для доменов, где у учётки не включён AES
        script += [f"addent -password -p {principal} -k {kvno} -e arcfour-hmac", password]
    script += [f"wkt {path}", "quit", ""]
    r = subprocess.run(["ktutil"], input="\n".join(script), capture_output=True, text=True, timeout=60)
    if r.returncode != 0 or not path.is_file():
        err = "\n".join(ln for ln in (r.stderr + r.stdout).splitlines() if password not in ln)
        print(f"ktutil не создал keytab:\n{err}", file=sys.stderr)
        return 1
    os.chmod(path, 0o600)
    print(f"keytab записан: {path}")
    if krb.kinit():
        print("Проверка kinit: OK")
        print("\n".join(krb.tickets))
        return 0
    path.unlink(missing_ok=True)
    print(f"Проверка kinit не прошла: {krb.last_error}\nkeytab удалён — проверьте пароль и имя учётки.", file=sys.stderr)
    return 1


def main(argv: list[str]) -> int:
    import argparse

    p = argparse.ArgumentParser(prog="python -m app.kerberos")
    sub = p.add_subparsers(dest="cmd", required=True)
    mk = sub.add_parser("make-keytab", help="создать keytab по паролю учётки и проверить kinit")
    mk.add_argument("principal", help="user@DOMAIN.RU")
    mk.add_argument("path", nargs="?", default=str(DEFAULT_KEYTAB))
    mk.add_argument("--kvno", type=int, default=1)
    mk.add_argument("--no-fetch-salt", action="store_true", help="не запрашивать соль у KDC")
    mk.add_argument("--rc4", action="store_true", help="добавить ключ RC4 (если в домене у учётки нет AES)")
    sub.add_parser("check", help="получить билет по KRB5_PRINCIPAL/KRB5_KEYTAB и показать klist")
    a = p.parse_args(argv)
    if a.cmd == "make-keytab":
        return _make_keytab(a.principal, Path(a.path), a.kvno, not a.no_fetch_salt, a.rc4)
    krb = Kerberos()
    if not krb.enabled:
        print("KRB5_PRINCIPAL не задан", file=sys.stderr)
        return 2
    krb.setup()
    print(f"krb5.conf: {krb.config_source}")
    ok = krb.kinit()
    print("\n".join(krb.tickets) if ok else f"Ошибка: {krb.last_error}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
