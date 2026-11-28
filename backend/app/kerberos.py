"""Kerberos для доменной авторизации в SFA из Linux-контейнера.

Контейнер не состоит в домене, поэтому билет он получает сам: `kinit` по keytab-файлу
доменной учётки и дальше регулярно обновляет его. Драйвер mssql-python с
`Trusted_Connection=yes` берёт билет из того же кэша (KRB5CCNAME).

Пароль вводится в UI (или командой make-keytab): по нему строится keytab, сам пароль
нигде не хранится. Когда пароль в домене меняется, старый ключ перестаёт подходить —
приложение замечает это при обновлении билета, просит ввести новый пароль и больше
не стучится в домен со старым ключом (иначе AD заблокирует учётку за неверные пароли).

Включается, если задан KRB5_PRINCIPAL или строка SFA_CONN_STR содержит
Trusted_Connection=yes (и в системе есть kinit, то есть мы в Linux-контейнере).
На Windows не нужен: там работает SSPI.
"""
from __future__ import annotations

import asyncio
import getpass
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
from datetime import date, datetime, timedelta
from pathlib import Path

log = logging.getLogger("price_to_sfa")

KRB_DIR = Path(os.getenv("KRB5_DIR", "/kerberos"))
GENERATED_CONF = Path("/tmp/krb5.conf")
DEFAULT_CCACHE = "FILE:/tmp/krb5cc_price_to_sfa"
ENCTYPES = ("aes256-cts-hmac-sha1-96", "aes128-cts-hmac-sha1-96")

# Ответы KDC, после которых повторять kinit тем же ключом нельзя: каждая попытка
# засчитывается домену как неверный пароль и ведёт к блокировке учётки.
AUTH_ERRORS: tuple[tuple[str, str, str], ...] = (
    ("password incorrect", "bad_password",
     "Пароль доменной учётки не подходит — скорее всего, его сменили. Введите новый пароль."),
    ("preauthentication failed", "bad_password",
     "Пароль доменной учётки не подходит — скорее всего, его сменили. Введите новый пароль."),
    ("password has expired", "expired",
     "Срок действия пароля истёк. Смените пароль в домене и введите новый."),
    ("password expired", "expired",
     "Срок действия пароля истёк. Смените пароль в домене и введите новый."),
    ("credentials have been revoked", "locked",
     "Учётка заблокирована или отключена в домене. Разблокируйте её и введите пароль заново."),
    ("not found in kerberos database", "no_principal",
     "Учётка не найдена в домене — проверьте имя и введите пароль заново."),
)


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def classify(message: str) -> tuple[str, str] | None:
    """(код, текст для UI), если ошибка — про учётные данные; None — сетевая/прочая (можно повторять)."""
    low = (message or "").lower()
    for needle, code, text in AUTH_ERRORS:
        if needle in low:
            return code, text
    return None


def realm_of(principal: str) -> str:
    return principal.rsplit("@", 1)[1].upper() if "@" in principal else ""


def normalize_principal(raw: str, default_realm: str = "") -> str:
    """user@domain.ru → user@DOMAIN.RU; без домена подставляется default_realm."""
    p = (raw or "").strip()
    if not p or any(c.isspace() for c in p):
        raise ValueError("Укажите учётку в виде user@DOMAIN.RU")
    if "\\" in p:
        raise ValueError("Укажите учётку в виде user@DOMAIN.RU, а не DOMAIN\\user")
    if "@" not in p:
        if not default_realm:
            raise ValueError("Укажите учётку полностью: user@DOMAIN.RU")
        p = f"{p}@{default_realm}"
    user, realm = p.rsplit("@", 1)
    if not user or not realm:
        raise ValueError("Укажите учётку в виде user@DOMAIN.RU")
    return f"{user}@{realm.upper()}"


def password_info(changed_on: str | None, max_days: int, warn_days: int, today: date) -> dict:
    """Напоминание о плановой смене пароля. level: ok | soon | due | unknown | off."""
    if max_days <= 0:
        return {"level": "off", "changed_on": changed_on}
    if not changed_on:
        return {"level": "unknown", "changed_on": None, "max_days": max_days}
    d = date.fromisoformat(changed_on)
    age = (today - d).days
    left = max_days - age
    level = "due" if left <= 0 else "soon" if left <= warn_days else "ok"
    return {"level": level, "changed_on": changed_on, "age_days": age, "days_left": left,
            "due_on": (d + timedelta(days=max_days)).isoformat(), "max_days": max_days}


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


def _filter(text: str, secret: str) -> str:
    return "\n".join(ln for ln in text.splitlines() if secret not in ln).strip()


class Kerberos:
    def __init__(self, conn_str: str | None = None) -> None:
        self.env_principal = _env("KRB5_PRINCIPAL") or None
        self.keytab = Path(_env("KRB5_KEYTAB") or KRB_DIR / "sfa.keytab")
        self.state_path = KRB_DIR / "state.json"
        self.refresh_min = max(5, int(_env("KRB5_REFRESH_MIN", "60") or 60))
        self.rc4 = _env("KRB5_RC4") in ("1", "true", "yes")
        trusted = "trusted_connection=yes" in (conn_str or "").replace(" ", "").lower()
        self.enabled = bool(self.env_principal) or (trusted and shutil.which("kinit") is not None)
        uc = os.environ.get("KRB5_CONFIG")  # свой путь пользователя, а не выставленный нами ранее
        self._user_conf = uc if uc and uc not in (str(GENERATED_CONF), str(KRB_DIR / "krb5.conf")) else None
        self._lock = threading.RLock()
        self.config_source: str | None = None
        self.last_ok_at: str | None = None
        self.last_error: str | None = None
        self.notice: str | None = None
        self.tickets: list[str] = []

    # ---- состояние на диске (общее с CLI make-keytab) --------------------------
    def state(self) -> dict:
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save_state(self, **changes) -> dict:
        st = {**self.state(), **changes, "updated_at": datetime.now().isoformat(timespec="seconds")}
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.state_path)
        return st

    @property
    def principal(self) -> str | None:
        return self.state().get("principal") or self.env_principal

    def problem(self) -> tuple[str, str] | None:
        """Почему нужен ввод пароля, или None, если всё в порядке."""
        if not self.enabled:
            return None
        st = self.state()
        if st.get("needs_password"):
            return st.get("problem") or "bad_password", st.get("problem_text") or "Введите пароль доменной учётки."
        if not self.principal:
            return "no_credentials", "Доменная учётка не задана — введите логин и пароль."
        if not self.keytab.is_file():
            return "no_keytab", "Пароль доменной учётки ещё не введён."
        return None

    # ---- окружение -----------------------------------------------------------
    def setup(self) -> None:
        """Кэш билетов и krb5.conf для этого процесса. Вызывать до первого подключения к SFA."""
        os.environ.setdefault("KRB5CCNAME", DEFAULT_CCACHE)
        self._configure(self.principal)

    def _configure(self, principal: str | None) -> None:
        if self._user_conf:
            self.config_source = f"KRB5_CONFIG={self._user_conf}"
            return
        own = KRB_DIR / "krb5.conf"
        if own.is_file():
            os.environ["KRB5_CONFIG"] = str(own)
            self.config_source = str(own)
            return
        realm = _env("KRB5_REALM") or realm_of(principal or "")
        if not realm:
            self.config_source = None
            return
        kdcs = _env("KRB5_KDC").replace(",", " ").split()
        GENERATED_CONF.write_text(render_krb5_conf(realm, kdcs), encoding="utf-8")
        os.environ["KRB5_CONFIG"] = str(GENERATED_CONF)
        self.config_source = f"сгенерирован: {realm}, KDC: {' '.join(kdcs) or 'из DNS'}"

    # ---- внешние команды (вынесены, чтобы подменять в тестах) ------------------
    def _kinit(self, keytab: Path, principal: str) -> tuple[bool, str]:
        try:
            r = subprocess.run(["kinit", "-k", "-t", str(keytab), principal],
                               capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as e:
            return False, f"kinit: {type(e).__name__}: {e}"
        return r.returncode == 0, (r.stderr + r.stdout).strip()

    def _ktutil(self, principal: str, password: str, path: Path, fetch_salt: bool = True) -> tuple[bool, str]:
        script: list[str] = []
        salt = " -f" if fetch_salt else ""
        for e in ENCTYPES:
            script += [f"addent -password -p {principal} -k 1 -e {e}{salt}", password]
        if self.rc4:  # для доменов, где у учётки не включён AES
            script += [f"addent -password -p {principal} -k 1 -e arcfour-hmac", password]
        script += [f"wkt {path}", "quit", ""]
        try:
            r = subprocess.run(["ktutil"], input="\n".join(script), capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as e:
            return False, f"ktutil: {type(e).__name__}"
        ok = r.returncode == 0 and path.is_file() and path.stat().st_size > 0
        return ok, _filter(r.stderr + r.stdout, password)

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

    # ---- получение билета ------------------------------------------------------
    def _on_success(self, out: str) -> None:
        self.last_ok_at = datetime.now().isoformat(sep=" ", timespec="seconds")
        self.last_error = None
        # kinit сам предупреждает, если KDC сообщил о скором истечении пароля
        self.notice = next((ln.strip() for ln in out.splitlines() if "expire" in ln.lower()), None)
        self.tickets = self.klist()

    def kinit(self, manual: bool = False) -> bool:
        """Получает билет по keytab. После ошибки учётных данных автоматически не повторяет —
        только вручную (manual=True) или после ввода нового пароля."""
        with self._lock:
            if not self.enabled:
                return False
            principal = self.principal
            if not principal or not self.keytab.is_file():
                self.last_error = (self.problem() or ("", "Нет учётки или keytab"))[1]
                return False
            if self.state().get("needs_password") and not manual:
                return False
            ok, out = self._kinit(self.keytab, principal)
            if ok:
                self._on_success(out)
                if self.state().get("needs_password"):
                    self._save_state(needs_password=False, problem=None, problem_text=None)
                log.info("Kerberos: получен билет для %s", principal)
                return True
            self.last_error = out or "kinit завершился с ошибкой"
            cls = classify(out)
            if cls:
                self._save_state(needs_password=True, problem=cls[0], problem_text=cls[1],
                                 problem_at=datetime.now().isoformat(timespec="seconds"))
                log.warning("Kerberos: %s (%s). Автоматические попытки остановлены до ввода пароля.",
                            cls[1], out)
            else:
                log.error("Kerberos: %s", out)
            return False

    def set_password(self, principal_raw: str, password: str, changed_on: date | None = None,
                     fetch_salt: bool = True) -> dict:
        """Строит keytab по паролю, проверяет kinit и только тогда заменяет действующий keytab."""
        if not self.enabled:
            return {"ok": False, "message": "Kerberos не включён: в SFA_CONN_STR нет Trusted_Connection=yes"}
        if not password:
            return {"ok": False, "message": "Пароль пустой"}
        with self._lock:
            try:
                principal = normalize_principal(principal_raw, _env("KRB5_REALM") or realm_of(self.principal or ""))
            except ValueError as e:
                return {"ok": False, "message": str(e)}
            changed = changed_on or date.today()
            if changed > date.today():
                return {"ok": False, "message": "Дата смены пароля не может быть в будущем"}
            self._configure(principal)
            KRB_DIR.mkdir(parents=True, exist_ok=True)
            tmp = self.keytab.with_name(f".{self.keytab.name}.new")
            tmp.unlink(missing_ok=True)
            try:
                ok, out = self._ktutil(principal, password, tmp, fetch_salt)
                if not ok:
                    self._configure(self.principal)
                    # соль запрашивается у KDC, поэтому здесь же всплывают «учётка заблокирована/не найдена»
                    cls = classify(out)
                    if cls:
                        return {"ok": False, "message": cls[1]}
                    errs = list(dict.fromkeys(ln.strip() for ln in out.splitlines()
                                              if ln.strip().startswith(("addent:", "wkt:", "ktutil:  addent"))))
                    return {"ok": False, "message": "Не удалось построить ключ по паролю: "
                                                    + ("; ".join(errs) or out or "ktutil")}
                os.chmod(tmp, 0o600)
                ok, out = self._kinit(tmp, principal)
                if not ok:
                    self._configure(self.principal)
                    cls = classify(out)
                    msg = "Пароль не подошёл" if cls and cls[0] == "bad_password" else (cls[1] if cls else out)
                    return {"ok": False, "message": f"{msg} ({out})" if cls else f"Вход не выполнен: {out}"}
                os.replace(tmp, self.keytab)
            finally:
                tmp.unlink(missing_ok=True)
            self._save_state(principal=principal, password_changed_on=changed.isoformat(),
                             password_entered_at=datetime.now().isoformat(timespec="seconds"),
                             needs_password=False, problem=None, problem_text=None)
            self._on_success(out)
            log.info("Kerberos: новый пароль для %s сохранён (как keytab), билет получен", principal)
            return {"ok": True, "message": f"Пароль принят, билет для {principal} получен"}

    # ---- статус и фоновое обновление -------------------------------------------
    def status(self, max_days: int = 90, warn_days: int = 7) -> dict | None:
        if not self.enabled:
            return None
        st = self.state()
        problem = self.problem()
        ticket = self.has_ticket()
        return {
            "principal": self.principal,
            "keytab": str(self.keytab),
            "keytab_found": self.keytab.is_file(),
            "config": self.config_source,
            "ticket": ticket,
            "last_ok_at": self.last_ok_at,
            "last_error": self.last_error,
            "notice": self.notice,
            "tickets": self.tickets if ticket else [],
            "refresh_min": self.refresh_min,
            "needs_password": problem is not None,
            "problem": problem[0] if problem else None,
            "problem_text": problem[1] if problem else None,
            "password": password_info(st.get("password_changed_on"), max_days, warn_days, date.today()),
        }

    async def loop(self, first_ok: bool) -> None:
        """Обновляет билет раз в KRB5_REFRESH_MIN минут (билет AD живёт ~10 ч).
        Сетевые ошибки — повтор раз в минуту; ошибки пароля — ждём ввода нового пароля."""
        ok = first_ok
        while True:
            await asyncio.sleep(self.refresh_min * 60 if ok else 60)
            if self.problem() is not None:
                ok = False
                continue
            ok = await asyncio.to_thread(self.kinit)


# ---- CLI: python -m app.kerberos ... -------------------------------------------
def main(argv: list[str]) -> int:
    import argparse

    p = argparse.ArgumentParser(prog="python -m app.kerberos")
    sub = p.add_subparsers(dest="cmd", required=True)
    mk = sub.add_parser("make-keytab", help="ввести пароль учётки: построить keytab и проверить kinit")
    mk.add_argument("principal", help="user@DOMAIN.RU")
    mk.add_argument("--changed-on", help="дата смены пароля в домене, YYYY-MM-DD (по умолчанию сегодня)")
    mk.add_argument("--no-fetch-salt", action="store_true", help="не запрашивать соль у KDC")
    sub.add_parser("check", help="получить билет по сохранённому keytab и показать klist")
    a = p.parse_args(argv)

    krb = Kerberos(_env("SFA_CONN_STR") or "Trusted_Connection=yes")
    krb.setup()
    if a.cmd == "make-keytab":
        password = getpass.getpass(f"Пароль {a.principal}: ")
        changed = date.fromisoformat(a.changed_on) if a.changed_on else None
        res = krb.set_password(a.principal, password, changed, not a.no_fetch_salt)
        print(res["message"], file=sys.stdout if res["ok"] else sys.stderr)
        if res["ok"]:
            print("\n".join(krb.tickets))
        return 0 if res["ok"] else 1
    print(f"krb5.conf: {krb.config_source}")
    ok = krb.kinit(manual=True)
    print("\n".join(krb.tickets) if ok else f"Ошибка: {krb.last_error}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
