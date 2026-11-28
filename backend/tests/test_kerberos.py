from app import kerberos as k


def test_realm_of():
    assert k.realm_of("svc_price@corp.example.ru") == "CORP.EXAMPLE.RU"
    assert k.realm_of("svc_price") == ""


def test_render_conf_with_and_without_kdc():
    conf = k.render_krb5_conf("CORP.EXAMPLE.RU", ["dc1.corp.example.ru", "dc2.corp.example.ru"])
    assert "default_realm = CORP.EXAMPLE.RU" in conf
    assert "dns_lookup_kdc = false" in conf
    assert "kdc = dc1.corp.example.ru" in conf and "kdc = dc2.corp.example.ru" in conf
    assert ".corp.example.ru = CORP.EXAMPLE.RU" in conf
    assert "udp_preference_limit = 0" in conf

    dns = k.render_krb5_conf("CORP.EXAMPLE.RU", [])
    assert "dns_lookup_kdc = true" in dns and "[realms]" not in dns


def test_disabled_without_principal(monkeypatch):
    monkeypatch.delenv("KRB5_PRINCIPAL", raising=False)
    krb = k.Kerberos()
    assert not krb.enabled and krb.status() is None and krb.kinit() is False


def test_setup_generates_conf(monkeypatch, tmp_path):
    monkeypatch.setenv("KRB5_PRINCIPAL", "svc@CORP.EXAMPLE.RU")
    monkeypatch.setenv("KRB5_KDC", "dc1.corp.example.ru, dc2.corp.example.ru")
    for var in ("KRB5_CONFIG", "KRB5CCNAME"):  # setenv+delenv: monkeypatch вернёт исходное состояние
        monkeypatch.setenv(var, "x")
        monkeypatch.delenv(var)
    monkeypatch.setattr(k, "KRB_DIR", tmp_path / "kerberos")
    monkeypatch.setattr(k, "GENERATED_CONF", tmp_path / "krb5.conf")
    krb = k.Kerberos()
    krb.setup()
    import os

    assert os.environ["KRB5_CONFIG"] == str(tmp_path / "krb5.conf")
    assert os.environ["KRB5CCNAME"] == k.DEFAULT_CCACHE
    assert "kdc = dc2.corp.example.ru" in (tmp_path / "krb5.conf").read_text(encoding="utf-8")

    # свой krb5.conf в папке kerberos важнее сгенерированного
    (tmp_path / "kerberos").mkdir()
    (tmp_path / "kerberos" / "krb5.conf").write_text("[libdefaults]\n", encoding="utf-8")
    monkeypatch.delenv("KRB5_CONFIG", raising=False)
    k.Kerberos().setup()
    assert os.environ["KRB5_CONFIG"] == str(tmp_path / "kerberos" / "krb5.conf")
