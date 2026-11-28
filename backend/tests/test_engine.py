"""Проверка ядра: маппинг, сверка с памятью отправок, история, запуск с фейковым SFA."""
from __future__ import annotations

import asyncio
from datetime import date, datetime

import pytest

from app import engine as eng
from app.config import Config, Group, Row, Settings, validate
from app.engine import ONLINE_KEY, Engine, build_candidates, decide
from app.sources import Curve, Quote, Snapshot
from app.store import Store


def curve(source: str, code: str, as_of: str, quotes: dict[str, float], requested: str | None = None,
          stale: bool = False) -> Curve:
    field = "model_mid_pct" if source == "swaps" else "par_spread_bp"
    return Curve(source, code, code, "RUB", as_of, requested, stale, "current", f"{as_of}T12:00:00Z",
                 {t: Quote(t, None, {field: v}) for t, v in quotes.items()})


def snap(*curves: Curve, errors: dict | None = None) -> Snapshot:
    s = Snapshot(None)
    for c in curves:
        s.curves[(c.source, c.code)] = c
    s.errors = errors or {}
    return s


def make_cfg(**settings) -> Config:
    return Config(
        settings=Settings(curves_api_url="http://x/curves", credit_api_url="http://x/credit",
                          history_market="EOD", **settings),
        groups=[
            Group(id="g1", name="OIS RUONIA", source="swaps", code="RUB-RUONIA-OIS", root="RUB OIS RUONIA",
                  rows=[Row(tenor=t, insid=f"RUB OIS RUONIA {t}") for t in ("1M", "2M", "1Y")]),
            Group(id="g2", name="CDS GAZP", source="cds", code="GAZP", root="RUB CDS GAZPROM",
                  field="par_spread_bp", decimals=2,
                  rows=[Row(tenor="1Y", insid="RUB CDS GAZPROM 1Y"), Row(tenor="5Y", insid="RUB CDS GAZPROM 5Y", enabled=False)]),
        ],
    )


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "t.db")
    yield s
    s.close()


NOW = datetime(2026, 11, 28, 10, 0, 0)


def online(cfg, sn):
    return build_candidates(cfg, sn, mode="online", day=NOW, day_key=ONLINE_KEY, market="OTC")


def test_build_candidates_maps_and_rounds():
    cfg = make_cfg()
    sn = snap(curve("swaps", "RUB-RUONIA-OIS", "2026-11-27", {"1M": 13.799908646, "1Y": 12.59780331}),
              curve("cds", "GAZP", "2026-11-27", {"1Y": 144.5922432}))
    c = {x.insid: x for x in online(cfg, sn)}
    assert c["RUB OIS RUONIA 1M"].price == 13.7999
    assert c["RUB OIS RUONIA 2M"].status == "no_tenor"
    assert c["RUB CDS GAZPROM 1Y"].price == 144.59
    assert "RUB CDS GAZPROM 5Y" not in c          # выключенная строка не участвует
    assert c["RUB OIS RUONIA 1Y"].day == NOW and c["RUB OIS RUONIA 1Y"].market == "OTC"


def test_api_error_and_missing_curve():
    cfg = make_cfg()
    sn = snap(errors={"cds": "boom"})
    c = {x.insid: x for x in online(cfg, sn)}
    assert c["RUB OIS RUONIA 1M"].status == "no_curve"
    assert c["RUB CDS GAZPROM 1Y"].status == "api_error"


def test_online_dedup_change_and_new_day(store):
    cfg = make_cfg()
    s = cfg.settings
    sn = snap(curve("swaps", "RUB-RUONIA-OIS", "2026-11-27", {"1M": 13.79991}))
    c1 = [x for x in online(cfg, sn) if x.insid == "RUB OIS RUONIA 1M"]
    decide(c1, store, s, NOW.date())
    assert c1[0].status == "new"
    store.record_sends(None, "online", [{"insid": c1[0].insid, "market": "OTC", "day_key": ONLINE_KEY,
                                         "price": c1[0].price, "day": "x", "curr": "RUB", "status": "new"}],
                       sent_at="2026-11-28 09:00:00")

    # та же цена (после округления) — не отправляем
    sn2 = snap(curve("swaps", "RUB-RUONIA-OIS", "2026-11-27", {"1M": 13.79994}))
    c2 = [x for x in online(cfg, sn2) if x.insid == "RUB OIS RUONIA 1M"]
    decide(c2, store, s, NOW.date())
    assert c2[0].status == "duplicate"

    # цена изменилась
    sn3 = snap(curve("swaps", "RUB-RUONIA-OIS", "2026-11-27", {"1M": 13.81}))
    c3 = [x for x in online(cfg, sn3) if x.insid == "RUB OIS RUONIA 1M"]
    decide(c3, store, s, NOW.date())
    assert c3[0].status == "changed" and c3[0].prev_price == 13.7999

    # на следующий день та же цена уходит один раз с новой датой ...
    c4 = [x for x in online(cfg, sn2) if x.insid == "RUB OIS RUONIA 1M"]
    decide(c4, store, s, date(2026, 11, 29))
    assert c4[0].status == "new_day"
    # ... а с выключенной опцией — нет
    cfg_off = make_cfg(online_resend_daily=False)
    c5 = [x for x in online(cfg_off, sn2) if x.insid == "RUB OIS RUONIA 1M"]
    decide(c5, store, cfg_off.settings, date(2026, 11, 29))
    assert c5[0].status == "duplicate"


def test_history_stale_skip_and_fill():
    cfg = make_cfg()
    d = "2026-11-22"  # воскресенье: кривая не строилась, API отдаёт пятничную
    sn = snap(curve("swaps", "RUB-RUONIA-OIS", "2026-11-20", {"1M": 13.5}, requested=d, stale=True))
    kw = dict(mode="history", day=datetime(2026, 11, 22), day_key=d, market="EOD")
    c = [x for x in build_candidates(cfg, sn, **kw) if x.insid == "RUB OIS RUONIA 1M"][0]
    assert c.status == "stale" and c.price == 13.5

    cfg_fill = make_cfg(history_send_stale=True)
    c = [x for x in build_candidates(cfg_fill, sn, **kw) if x.insid == "RUB OIS RUONIA 1M"][0]
    assert c.status == "" and c.day == datetime(2026, 11, 22)

    sn_ok = snap(curve("swaps", "RUB-RUONIA-OIS", d, {"1M": 13.6}, requested=d))
    c = [x for x in build_candidates(cfg, sn_ok, **kw) if x.insid == "RUB OIS RUONIA 1M"][0]
    assert c.status == "" and c.price == 13.6


def test_validate_catches_duplicates_and_bad_fields():
    cfg = make_cfg()
    cfg.groups[1].rows[0].insid = "rub ois ruonia 1m"   # дубль без учёта регистра
    cfg.groups[0].field = "par_spread_bp"               # не подходит для свопов
    cfg.groups[0].rows.append(Row(tenor="1y", insid="X"))  # срок 1Y дважды
    errors, _ = validate(cfg)
    assert any("замаплен дважды" in e for e in errors)
    assert any("не подходит" in e for e in errors)
    assert any("1Y указан дважды" in e for e in errors)
    assert validate(make_cfg())[0] == []
    bad = make_cfg(sfa_table="t; DROP TABLE x")
    assert any("таблицы" in e for e in validate(bad)[0])


class FakeWriter:
    configured = True

    def __init__(self, fail: bool = False):
        self.rows: list = []
        self.fail = fail

    def write(self, table, rows):
        if self.fail:
            raise RuntimeError("SFA down")
        self.rows += rows
        return len(rows)


def test_engine_run_sends_once_and_survives_sfa_failure(store, monkeypatch):
    cfg = make_cfg(dry_run=False)
    store.save_config(cfg.model_dump(), None)
    prices = {"1M": 13.7999, "1Y": 12.5}

    async def fake_fetch(settings, on_date=None, sources=("swaps", "cds"), client=None):
        if on_date is None:
            return snap(curve("swaps", "RUB-RUONIA-OIS", "2026-11-27", prices),
                        curve("cds", "GAZP", "2026-11-27", {"1Y": 144.59}))
        d = on_date.isoformat()
        return snap(curve("swaps", "RUB-RUONIA-OIS", d, {"1M": 13.0 + on_date.day / 100, "1Y": 12.0}, requested=d),
                    curve("cds", "GAZP", d, {"1Y": 140.0}, requested=d))

    monkeypatch.setattr(eng, "fetch_snapshot", fake_fetch)

    # SFA недоступна — ничего не запоминаем
    bad = Engine(store, FakeWriter(fail=True))
    r = asyncio.run(bad.run("online", "manual"))
    assert r["status"] == "error" and store.list_state() == []

    w = FakeWriter()
    e = Engine(store, w)
    r1 = asyncio.run(e.run("online", "manual"))
    assert r1["sent"] == 3 and len(w.rows) == 3
    day, price, insid, market, curr = w.rows[0]
    assert market == "OTC" and curr == "RUB" and isinstance(day, datetime)

    r2 = asyncio.run(e.run("online", "manual"))
    assert r2["sent"] == 0 and r2["counts"].get("duplicate") == 3

    prices["1Y"] = 12.6
    r3 = asyncio.run(e.run("online", "manual"))
    assert r3["sent"] == 1 and w.rows[-1][2] == "RUB OIS RUONIA 1Y"

    h1 = asyncio.run(e.run("history", "manual"))
    assert h1["sent"] == 7 * 3                       # 7 дней × (1M, 1Y RUONIA + GAZP 1Y)
    assert {r[3] for r in w.rows[-21:]} == {"EOD"}
    assert all(r[0].hour == 0 for r in w.rows[-21:])
    h2 = asyncio.run(e.run("history", "manual"))
    assert h2["sent"] == 0

    sends = store.list_sends()
    assert len(sends) == 3 + 1 + 21


def test_dry_run_does_not_write_or_remember(store, monkeypatch):
    cfg = make_cfg(dry_run=True)
    store.save_config(cfg.model_dump(), None)

    async def fake_fetch(settings, on_date=None, sources=("swaps", "cds"), client=None):
        return snap(curve("swaps", "RUB-RUONIA-OIS", "2026-11-27", {"1M": 1.0}))

    monkeypatch.setattr(eng, "fetch_snapshot", fake_fetch)
    w = FakeWriter()
    r = asyncio.run(Engine(store, w).run("online", "manual"))
    assert r["status"] == "dry_run" and r["to_send"] == 1
    assert w.rows == [] and store.list_state() == []
