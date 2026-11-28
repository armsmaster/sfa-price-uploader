import asyncio
import os
from datetime import date, timedelta
from pathlib import Path

import pytest

from app import kerberos as k


@pytest.fixture
def krbdir(monkeypatch, tmp_path):
    d = tmp_path / "kerberos"
    d.mkdir()
    monkeypatch.setattr(k, "KRB_DIR", d)
    monkeypatch.setattr(k, "GENERATED_CONF", tmp_path / "krb5.conf")
    for var in ("KRB5_CONFIG", "KRB5CCNAME", "KRB5_PRINCIPAL", "KRB5_KEYTAB", "KRB5_REALM", "KRB5_KDC"):
        monkeypatch.setenv(var, "x")  # setenv+delenv: monkeypatch вернёт исходное состояние
        monkeypatch.delenv(var)
    monkeypatch.setattr(k.shutil, "which", lambda name: "/usr/bin/" + name)
    return d


class FakeKrb(k.Kerberos):
    """Kerberos без внешних команд: kinit/ktutil подменены и считают вызовы."""

    def __init__(self, conn="Trusted_Connection=yes", password="right", **kw):
        super().__init__(conn, **kw)
        self.domain_password = password
        self.kinit_calls = 0
        self.ticket = False

    def _ktutil(self, principal, password, path, fetch_salt=True):
        path.write_text(f"key-for:{password}", encoding="utf-8")
        return True, ""

    def _kinit(self, keytab, principal):
        self.kinit_calls += 1
        if Path(keytab).read_text(encoding="utf-8") == f"key-for:{self.domain_password}":
            self.ticket = True
            return True, ""
        return False, "kinit: Password incorrect while getting initial credentials"

    def klist(self):
        return ["krbtgt/CORP.EXAMPLE.RU@CORP.EXAMPLE.RU"] if self.ticket else []

    def has_ticket(self):
        return self.ticket


def test_classify():
    assert k.classify("kinit: Password incorrect while getting initial credentials")[0] == "bad_password"
    assert k.classify("kinit: Preauthentication failed while getting initial credentials")[0] == "bad_password"
    assert k.classify("kinit: Password has expired while getting initial credentials")[0] == "expired"
    assert k.classify("kinit: Client's credentials have been revoked while getting initial credentials")[0] == "locked"
    assert k.classify("kinit: Client 'x@Y' not found in Kerberos database while getting initial credentials")[0] == "no_principal"
    assert k.classify("kinit: Cannot contact any KDC for realm 'CORP' while getting initial credentials") is None
    assert k.classify("kinit: Resource temporarily unavailable while getting initial credentials") is None


def test_normalize_principal():
    assert k.normalize_principal(" ivanov@corp.example.ru ") == "ivanov@CORP.EXAMPLE.RU"
    assert k.normalize_principal("ivanov", "CORP.EXAMPLE.RU") == "ivanov@CORP.EXAMPLE.RU"
    for bad in ("", "ivanov", "CORP\\ivanov", "iva nov@corp.ru", "@corp.ru"):
        with pytest.raises(ValueError):
            k.normalize_principal(bad)


def test_password_info_levels():
    today = date(2026, 11, 28)
    ago = lambda n: (today - timedelta(days=n)).isoformat()  # noqa: E731
    assert k.password_info(ago(10), 90, 7, today) | {} == {
        "level": "ok", "changed_on": ago(10), "age_days": 10, "days_left": 80,
        "due_on": (today + timedelta(days=80)).isoformat(), "max_days": 90}
    assert k.password_info(ago(83), 90, 7, today)["level"] == "soon"
    assert k.password_info(ago(90), 90, 7, today)["level"] == "due"
    assert k.password_info(ago(120), 90, 7, today)["days_left"] == -30
    assert k.password_info(None, 90, 7, today)["level"] == "unknown"
    assert k.password_info(ago(500), 0, 7, today)["level"] == "off"


def test_render_conf_with_and_without_kdc():
    conf = k.render_krb5_conf("CORP.EXAMPLE.RU", ["dc1.corp.example.ru", "dc2.corp.example.ru"])
    assert "default_realm = CORP.EXAMPLE.RU" in conf and "dns_lookup_kdc = false" in conf
    assert "kdc = dc1.corp.example.ru" in conf and "kdc = dc2.corp.example.ru" in conf
    assert "udp_preference_limit = 0" in conf
    dns = k.render_krb5_conf("CORP.EXAMPLE.RU", [])
    assert "dns_lookup_kdc = true" in dns and "[realms]" not in dns


def test_enabled_only_with_trusted_connection_or_principal(krbdir, monkeypatch):
    assert not k.Kerberos("SERVER=x;UID=a;PWD=b").enabled
    assert k.Kerberos("SERVER=x;Trusted_Connection = yes;").enabled
    monkeypatch.setattr(k.shutil, "which", lambda name: None)  # Windows: нет kinit, работает SSPI
    assert not k.Kerberos("SERVER=x;Trusted_Connection=yes").enabled
    monkeypatch.setenv("KRB5_PRINCIPAL", "svc@CORP.EXAMPLE.RU")
    assert k.Kerberos("SERVER=x;UID=a;PWD=b").enabled


def test_no_credentials_until_password_entered(krbdir):
    krb = FakeKrb()
    assert krb.problem()[0] == "no_credentials"
    assert krb.kinit() is False and krb.kinit_calls == 0
    st = krb.status()
    assert st["needs_password"] and st["password"]["level"] == "unknown"


def test_set_password_success_and_wrong_password(krbdir):
    krb = FakeKrb(password="right")
    res = krb.set_password("ivanov@corp.example.ru", "wrong", date(2026, 11, 1))
    assert not res["ok"] and "не подош" in res["message"]
    assert not krb.keytab.exists() and krb.state() == {}          # ничего не сохранили
    assert not any(krbdir.glob(".*.new"))                          # временный keytab удалён

    res = krb.set_password("ivanov@corp.example.ru", "right", date(2026, 11, 1))
    assert res["ok"], res
    st = krb.state()
    assert st["principal"] == "ivanov@CORP.EXAMPLE.RU" and st["password_changed_on"] == "2026-11-01"
    assert "right" not in (krbdir / "state.json").read_text(encoding="utf-8")  # пароля в состоянии нет
    assert krb.problem() is None and krb.status()["ticket"]

    # повторный неверный пароль не ломает действующий keytab
    before = krb.keytab.read_text(encoding="utf-8")
    assert not krb.set_password("ivanov@CORP.EXAMPLE.RU", "typo")["ok"]
    assert krb.keytab.read_text(encoding="utf-8") == before and krb.problem() is None

    assert not krb.set_password("ivanov@CORP.EXAMPLE.RU", "right", date.today() + timedelta(days=1))["ok"]


def test_locked_account_reported_from_ktutil(krbdir):
    krb = FakeKrb()
    krb._ktutil = lambda *a, **kw: (False, "addent: Client's credentials have been revoked while adding new entry\n"
                                           "addent: Client's credentials have been revoked while adding new entry")
    res = krb.set_password("ivanov@CORP.EXAMPLE.RU", "x")
    assert not res["ok"] and res["message"].startswith("Учётка заблокирована")
    assert krb.kinit_calls == 0 and not krb.keytab.exists()


def test_password_change_stops_automatic_retries(krbdir):
    krb = FakeKrb(password="old")
    assert krb.set_password("ivanov@CORP.EXAMPLE.RU", "old")["ok"]
    calls = krb.kinit_calls

    krb.domain_password = "new"            # пароль сменили в домене
    assert krb.kinit() is False            # плановое обновление: одна неудачная попытка
    assert krb.kinit_calls == calls + 1
    assert krb.problem()[0] == "bad_password"
    for _ in range(5):                     # дальше в домен не ходим
        assert krb.kinit() is False
    assert krb.kinit_calls == calls + 1

    # флаг переживает перезапуск приложения
    again = FakeKrb(password="new")
    assert again.problem()[0] == "bad_password"
    assert again.kinit() is False and again.kinit_calls == 0

    # ручная попытка разрешена, но тоже одна
    assert again.kinit(manual=True) is False and again.kinit_calls == 1

    assert again.set_password("ivanov@CORP.EXAMPLE.RU", "new")["ok"]
    assert again.problem() is None and again.kinit() is True


def test_network_errors_keep_retrying(krbdir):
    krb = FakeKrb(password="p")
    assert krb.set_password("ivanov@CORP.EXAMPLE.RU", "p")["ok"]
    krb._kinit = lambda keytab, principal: (False, "kinit: Cannot contact any KDC for realm 'CORP.EXAMPLE.RU'")
    assert krb.kinit() is False
    assert krb.problem() is None and not krb.state().get("needs_password")


def test_loop_does_not_touch_domain_while_password_needed(krbdir, monkeypatch):
    krb = FakeKrb(password="new")
    krb._save_state(principal="ivanov@CORP.EXAMPLE.RU", needs_password=True, problem="bad_password",
                    problem_text="x")
    krb.keytab.write_text("key-for:old", encoding="utf-8")
    ticks = []

    async def fake_sleep(sec):
        ticks.append(sec)
        if len(ticks) > 5:
            raise asyncio.CancelledError

    monkeypatch.setattr(k.asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(krb.loop(first_ok=False))
    assert krb.kinit_calls == 0 and ticks == [60] * 6


def test_setup_generates_conf_and_prefers_own(krbdir, tmp_path):
    os.environ["KRB5_KDC"] = "dc1.corp.example.ru, dc2.corp.example.ru"
    krb = FakeKrb()
    krb._save_state(principal="svc@CORP.EXAMPLE.RU")
    krb.setup()
    assert os.environ["KRB5_CONFIG"] == str(tmp_path / "krb5.conf")
    assert os.environ["KRB5CCNAME"] == k.DEFAULT_CCACHE
    assert "kdc = dc2.corp.example.ru" in (tmp_path / "krb5.conf").read_text(encoding="utf-8")

    (krbdir / "krb5.conf").write_text("[libdefaults]\n", encoding="utf-8")
    FakeKrb().setup()
    assert os.environ["KRB5_CONFIG"] == str(krbdir / "krb5.conf")
    del os.environ["KRB5_KDC"]
