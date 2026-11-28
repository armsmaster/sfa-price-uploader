import httpx

from app import sfa
from app.sources import _err


def test_tls_reset_hint(monkeypatch):
    err = ("OperationalError: Driver Error: Client unable to establish connection; "
           "DDBC Error: [Microsoft]TCP Provider: Error code 0x2746")
    monkeypatch.delenv("OPENSSL_CONF", raising=False)
    assert "SFA_LEGACY_TLS=1" in sfa.explain(err)
    monkeypatch.setenv("OPENSSL_CONF", "/app/openssl-legacy-tls.cnf")
    assert sfa.legacy_tls() and "даже с разрешённым старым TLS" in sfa.explain(err)


def test_diag_parse_server_and_prelogin():
    from app import sfa_diag as d

    assert d.parse_server("SERVER=sfa1,1433;DATABASE=x") == ("sfa1", 1433, None)
    assert d.parse_server("Driver=x;Server=tcp:sfa1.corp.ru, 1444 ;UID=a") == ("sfa1.corp.ru", 1444, None)
    assert d.parse_server("Data Source=sfa1\\FA;Trusted_Connection=yes") == ("sfa1", None, "FA")
    assert d.run("DATABASE=x")[0].startswith("✗")
    assert "SQL Browser" in d.run("SERVER=sfa1\\FA;DATABASE=x")[0]
    # ответ сервера на PRELOGIN: VERSION 10.50.6000, ENCRYPTION=3 (обязательно)
    resp = bytes([0x00, 0x00, 0x0B, 0x00, 0x06, 0x01, 0x00, 0x11, 0x00, 0x01, 0xFF,
                  10, 50, 0x17, 0x70, 0x00, 0x00, 0x03])
    assert d._parse_prelogin(resp) == {"version": (10, 50, 6000), "encryption": 3}
    pkt = d._prelogin()
    assert pkt[0] == 0x12 and int.from_bytes(pkt[2:4], "big") == len(pkt)


def test_other_hints():
    assert "SPN" in sfa.explain("GSSAPI: Server not found in Kerberos database")
    assert "не отвечает" in sfa.explain("Login timeout expired; TCP Provider: Error code 0x2AF9")
    assert "доступа" in sfa.explain("Login failed for user 'CORP\\ivanov'")
    assert sfa.explain("something else") is None
    msg = sfa.describe(RuntimeError("TCP Provider: Error code 0x2746"))
    assert msg.startswith("RuntimeError: ") and "\n→ " in msg


def test_api_dns_hint():
    req = httpx.Request("GET", "http://mow01-s08432.corp.ru:8082/api/curves/public/v1/swaps")
    e = httpx.ConnectError("[Errno -5] No address associated with hostname", request=req)
    assert "host.docker.internal" in _err(e)
    e2 = httpx.ConnectError("All connection attempts failed", request=req)
    assert "host.docker.internal" not in _err(e2)
