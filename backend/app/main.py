"""HTTP API и раздача фронтенда."""
from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

APP_VERSION = "1.3.1"
ROOT = Path(__file__).resolve().parents[2]


def _load_env_file() -> None:
    """Для запуска без Docker: подхватываем .env из корня проекта (переменные окружения важнее)."""
    path = Path(os.getenv("ENV_FILE") or ROOT / ".env")
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


_load_env_file()

from .config import CDS_FIELDS, SWAP_FIELDS, Config, validate  # noqa: E402
from .engine import Engine, local_now  # noqa: E402
from .kerberos import Kerberos  # noqa: E402
from .scheduler import META_HISTORY_DATE, Scheduler  # noqa: E402
from .sfa import SfaWriter, describe, legacy_tls, mask  # noqa: E402
from .sources import fetch_snapshot  # noqa: E402
from .store import ConfigConflict, Store  # noqa: E402

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("price_to_sfa")

DATA_DIR = Path(os.getenv("DATA_DIR") or ROOT / "data")
FRONTEND_DIR = Path(os.getenv("FRONTEND_DIR") or ROOT / "frontend")

store = Store(DATA_DIR / "app.db")
writer = SfaWriter(os.getenv("SFA_CONN_STR"))
engine = Engine(store, writer)
scheduler = Scheduler(engine)
kerberos = Kerberos(os.getenv("SFA_CONN_STR"))

Mode = Literal["online", "history"]


def _ensure_config() -> None:
    body, _ = store.get_config()
    if body is None:
        store.save_config(Config().model_dump(), None)
        log.info("Создана конфигурация по умолчанию")
        return
    try:
        Config.model_validate(body)
    except ValidationError as e:
        log.error("Сохранённая конфигурация не читается: %s", e)


@asynccontextmanager
async def lifespan(_: FastAPI):
    import asyncio

    _ensure_config()
    store.purge()
    krb_task = None
    if kerberos.enabled:
        try:
            kerberos.setup()
            log.info("Kerberos: %s, krb5.conf: %s", kerberos.principal or "учётка не задана",
                     kerberos.config_source)
            problem = kerberos.problem()
            if problem:  # пароль ещё не введён или старый уже не подходит — в домен не стучимся
                log.warning("Kerberos: %s", problem[1])
                first_ok = False
            else:
                first_ok = await asyncio.to_thread(kerberos.kinit)
        except Exception as e:  # noqa: BLE001 — приложение должно подняться, ошибка будет видна в UI
            kerberos.last_error = f"{type(e).__name__}: {e}"
            log.error("Kerberos: %s", kerberos.last_error)
            first_ok = False
        krb_task = asyncio.create_task(kerberos.loop(first_ok), name="kerberos")
    if os.getenv("SCHEDULER", "1") != "0":
        scheduler.start()
    log.info("price-to-sfa %s: данные в %s, SFA %s", APP_VERSION, DATA_DIR,
             "настроен" if writer.configured else "НЕ настроен (SFA_CONN_STR)")
    yield
    if krb_task:
        krb_task.cancel()
    await scheduler.stop()
    store.close()


app = FastAPI(title="Price → SFA", version=APP_VERSION, lifespan=lifespan,
              docs_url="/api/docs", openapi_url="/api/openapi.json")


def _parse_config(body: Any) -> Config:
    try:
        cfg = Config.model_validate(body)
    except ValidationError as e:
        msgs = [f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in e.errors()]
        raise HTTPException(422, {"errors": msgs, "warnings": []}) from None
    errors, warnings = validate(cfg)
    if errors:
        raise HTTPException(422, {"errors": errors, "warnings": warnings})
    return cfg


# ---- служебное ---------------------------------------------------------------
@app.get("/api/health")
def health() -> dict:
    return {"status": "ok", "version": APP_VERSION}


@app.get("/api/status")
def status() -> dict:
    cfg = engine.config()
    s = cfg.settings
    _, warnings = validate(cfg)
    if not writer.configured:
        warnings.insert(0, "Не задана строка подключения к SFA (SFA_CONN_STR) — отправка невозможна")
    # состояние Kerberos (пароль, билет, напоминание) UI показывает отдельной плашкой
    krb = kerberos.status(s.kerberos_password_days, s.kerberos_warn_days)

    def mode_state(mode: str) -> dict:
        st = engine.state[mode]
        return {"last": st["last"] or store.last_run(mode), "next_run_at": st["next_run_at"],
                "running": st["running"]}

    return {
        "version": APP_VERSION,
        "now": local_now(s).isoformat(sep=" "),
        "dry_run": s.dry_run,
        "sfa": {"configured": writer.configured, "conn": mask(writer.conn_str), "table": s.sfa_table,
                "legacy_tls": legacy_tls()},
        "kerberos": krb,
        "online": {"enabled": s.online_enabled, "interval_sec": s.online_interval_sec,
                   "market": s.online_market, **mode_state("online")},
        "history": {"enabled": s.history_enabled, "time": s.history_time, "days": s.history_days,
                    "market": s.history_market, "last_success_date": store.meta_get(META_HISTORY_DATE),
                    **mode_state("history")},
        "groups": sum(1 for g in cfg.groups if g.enabled),
        "instruments": sum(1 for g in cfg.groups if g.enabled for r in g.rows if r.enabled),
        "warnings": warnings,
    }


# ---- конфигурация ------------------------------------------------------------
@app.get("/api/config")
def get_config() -> dict:
    body, rev = store.get_config()
    cfg = Config.model_validate(body or {})
    return {"rev": rev, "config": cfg.model_dump(), "warnings": validate(cfg)[1]}


@app.put("/api/config")
def put_config(payload: dict = Body(...)) -> dict:
    cfg = _parse_config(payload.get("config"))
    try:
        rev = store.save_config(cfg.model_dump(), payload.get("rev"))
    except ConfigConflict as e:
        raise HTTPException(409, {"errors": [str(e)], "warnings": []}) from None
    return {"rev": rev, "config": cfg.model_dump(), "warnings": validate(cfg)[1]}


@app.get("/api/config/export")
def export_config() -> JSONResponse:
    body, rev = store.get_config()
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    return JSONResponse(
        {"app": "price-to-sfa", "version": APP_VERSION, "exported_at": datetime.now().isoformat(timespec="seconds"),
         "rev": rev, "config": Config.model_validate(body or {}).model_dump()},
        headers={"Content-Disposition": f'attachment; filename="price-to-sfa-config-{stamp}.json"'},
    )


@app.post("/api/config/import")
def import_config(payload: dict = Body(...)) -> dict:
    body = payload.get("config") if "config" in payload and "settings" not in payload else payload
    cfg = _parse_config(body)
    rev = store.save_config(cfg.model_dump(), None)
    log.info("Импортирована конфигурация: %d групп", len(cfg.groups))
    return {"rev": rev, "config": cfg.model_dump(), "warnings": validate(cfg)[1]}


# ---- данные API цен ----------------------------------------------------------
@app.get("/api/catalog")
async def catalog() -> dict:
    """Что сейчас публикуют API: кривые/контрольные лица, сроки и значения — для редактора маппинга."""
    s = engine.config().settings
    snap = await fetch_snapshot(s)
    out: dict[str, Any] = {"swaps": [], "cds": [], "errors": snap.errors,
                           "fields": {"swaps": SWAP_FIELDS, "cds": list(CDS_FIELDS)}}
    puf: set[str] = set()
    for (src, _), c in sorted(snap.curves.items()):
        out[src].append(c.to_dict())
        for q in c.quotes.values():
            puf |= {k for k in q.values if k.startswith("puf_pct.")}
    out["fields"]["cds"] += sorted(puf, key=lambda k: int(k.split(".")[1]))
    return out


@app.get("/api/preview/{mode}")
async def preview(mode: Mode) -> dict:
    return await engine.preview(mode)


@app.post("/api/run/{mode}")
async def run(mode: Mode) -> dict:
    return await engine.run(mode, "manual")


@app.post("/api/sfa/test")
async def sfa_test() -> dict:
    import asyncio

    table = engine.config().settings.sfa_table
    if kerberos.enabled and not await asyncio.to_thread(kerberos.has_ticket):
        problem = kerberos.problem()
        if problem:
            return {"ok": False, "message": f"Kerberos: {problem[1]}"}
        if not await asyncio.to_thread(kerberos.kinit):
            return {"ok": False, "message": f"Kerberos: нет билета — {kerberos.last_error}"}
    try:
        msg = await asyncio.to_thread(writer.test, table)
        return {"ok": True, "message": msg}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "message": describe(e)}


@app.post("/api/sfa/diag")
async def sfa_diag() -> dict:
    """Пошаговая проверка пути до SFA: DNS, порт, версия SQL Server, TLS (без входа и записи)."""
    import asyncio

    from . import sfa_diag as diag

    return {"lines": await asyncio.to_thread(diag.run, writer.conn_str)}


@app.post("/api/kerberos/kinit")
async def kerberos_kinit() -> dict:
    import asyncio

    if not kerberos.enabled:
        raise HTTPException(400, "Kerberos не включён: в SFA_CONN_STR нет Trusted_Connection=yes")
    s = engine.config().settings
    ok = await asyncio.to_thread(kerberos.kinit, True)  # ручная попытка — одна, даже после ошибки пароля
    return {"ok": ok, "message": None if ok else kerberos.last_error,
            "status": kerberos.status(s.kerberos_password_days, s.kerberos_warn_days)}


@app.post("/api/kerberos/credentials")
async def kerberos_credentials(payload: dict = Body(...)) -> dict:
    """Пароль доменной учётки → keytab. Пароль не сохраняется, не логируется и не возвращается.
    Тело разбирается вручную, чтобы ошибка валидации не отразила пароль в ответе."""
    import asyncio
    from datetime import date

    if not kerberos.enabled:
        raise HTTPException(400, "Kerberos не включён: в SFA_CONN_STR нет Trusted_Connection=yes")
    principal = payload.get("principal") if isinstance(payload.get("principal"), str) else ""
    password = payload.get("password") if isinstance(payload.get("password"), str) else ""
    changed_raw = payload.get("changed_on") or None
    try:
        changed = date.fromisoformat(changed_raw) if isinstance(changed_raw, str) else None
    except ValueError:
        return {"ok": False, "message": "Дата смены пароля должна быть в формате ГГГГ-ММ-ДД"}
    res = await asyncio.to_thread(kerberos.set_password, principal, password, changed)
    s = engine.config().settings
    return {**res, "status": kerberos.status(s.kerberos_password_days, s.kerberos_warn_days)}


# ---- журнал и память отправок -----------------------------------------------
@app.get("/api/log/runs")
def log_runs(mode: Mode | None = None, limit: int = Query(200, le=2000)) -> list[dict]:
    return store.list_runs(mode, limit)


@app.get("/api/log/sends")
def log_sends(mode: Mode | None = None, insid: str | None = None, run_id: int | None = None,
              limit: int = Query(300, le=5000)) -> list[dict]:
    return store.list_sends(mode, insid, run_id, limit)


@app.get("/api/state")
def sent_state(mode: Mode | None = None, insid: str | None = None, limit: int = Query(500, le=5000)) -> list[dict]:
    return store.list_state(mode, insid, limit)


@app.post("/api/state/reset")
def reset_state(payload: dict = Body(default={})) -> dict:
    mode = payload.get("mode") or None
    if mode not in (None, "online", "history"):
        raise HTTPException(422, "mode: online | history | пусто")
    n = store.reset_state(mode, payload.get("insid") or None)
    log.info("Сброшена память отправок: mode=%s insid=%s, удалено %d", mode, payload.get("insid"), n)
    return {"deleted": n}


if FRONTEND_DIR.is_dir():
    app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
