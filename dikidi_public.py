"""Чтение свободных окон Марии из Dikidi — БЕЗ логина и пароля.

Это те же запросы, что делает любой клиент на её странице записи
dikidi.net/2084744, когда нажимает «Записаться» и листает календарь.
Ничего не меняем: только смотрим услуги, даты и свободное время.

Ручки (проверено 07.12.2026):
  GET /ajax/newrecord/get_categories/      ?company_id
  GET /ajax/newrecord/get_services/        ?company_id&category_id
  GET /ajax/newrecord/get_masters/         ?company_id&services_id[]=...
  GET /ajax/newrecord/get_times/           ?company_id&services_id[]&master_id&date
"""
from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta

import requests

import config

log = logging.getLogger("maria-bot.dikidi")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

_services_cache: dict | None = None
_services_ts: float = 0.0
# Прайс живёт 30 минут: если Мария поменяла услуги/цены в Dikidi,
# бот подтянет новое без перезапуска. /reload сбрасывает сразу.
SERVICES_TTL_SEC = 30 * 60
_master_cache: dict[int, dict] = {}


def _session() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "user-agent": UA,
        "accept": "application/json, text/javascript, */*; q=0.01",
        "x-requested-with": "XMLHttpRequest",
        "referer": config.DIKIDI_URL,
    })
    return s


def _get(path: str, **params) -> dict:
    try:
        r = _session().get("https://dikidi.net" + path,
                           params={"company_id": config.DIKIDI_COMPANY, **params},
                           timeout=20)
        data = r.json()
        if data.get("error"):
            log.warning("dikidi %s: %s", path, data.get("message"))
            return {}
        return data
    except Exception:
        log.exception("dikidi %s недоступен", path)
        return {}


def services() -> dict[str, dict]:
    """Все услуги Марии: id -> {title, cost, time}.

    Кеш с TTL: SERVICES_TTL_SEC (30 минут). /reload сбрасывает его сразу.
    """
    global _services_cache, _services_ts
    if _services_cache is not None and time.time() - _services_ts < SERVICES_TTL_SEC:
        return _services_cache

    out: dict[str, dict] = {}
    cats = _get("/ajax/newrecord/get_categories/").get("categories", {})
    for cat_id in cats:
        data = _get("/ajax/newrecord/get_services/", category_id=cat_id)
        for sid, svc in (data.get("services") or {}).items():
            out[sid] = {
                "id": sid,
                "title": (svc.get("title") or "").strip(),
                "cost": float(svc.get("cost") or 0),
                "time": int(float(svc.get("time") or 0)),
            }
    if out:
        _services_cache = out
        _services_ts = time.time()
    return out


def reload() -> None:
    """Сбросить кеш прайса: следующий вызов services() сходит в Dikidi заново.

    Вызывается из команды /reload и при старте бота.
    """
    global _services_cache, _services_ts, _master_cache
    _services_cache = None
    _services_ts = 0.0
    _master_cache = {}
    log.info("кеш прайса сброшен")


def last_loaded() -> float:
    """Когда прайс реально загружен (unix ts). 0 — ещё не загружался."""
    return _services_ts


def find_service(sid: str) -> dict | None:
    return services().get(str(sid))


def master_for(service_id: str) -> dict | None:
    """Мастер, который делает услугу, и ближайшие даты."""
    if service_id in _master_cache:
        return _master_cache[service_id]
    data = _get("/ajax/newrecord/get_masters/", **{"services_id[]": service_id})
    masters = data.get("masters") or {}
    if not masters:
        return None
    mid = list(masters)[0]
    info = {"id": mid,
            "name": masters[mid].get("username", ""),
            "dates": data.get("dates_true") or [],
            "near": data.get("date_near", "")}
    _master_cache[service_id] = info
    return info


def free_times(service_id: str, day: date) -> list[datetime]:
    """Свободные слоты под услугу в конкретный день."""
    master = master_for(service_id)
    if not master:
        return []
    data = _get("/ajax/newrecord/get_times/",
                **{"services_id[]": service_id,
                   "master_id": master["id"],
                   "date": day.strftime("%Y-%m-%d")})
    raw = data.get("times") or {}
    times: list[datetime] = []
    for _mid, items in raw.items():
        for item in items or []:
            try:
                times.append(datetime.strptime(item, "%Y-%m-%d %H:%M:%S"))
            except (ValueError, TypeError):
                continue
    return sorted(times)


def free_days(service_id: str, limit: int = 12) -> list[date]:
    """Дни, в которые есть окна, в порядке ближайших."""
    master = master_for(service_id)
    if not master:
        return []
    days: list[date] = []
    for raw in master["dates"][:limit]:
        try:
            days.append(date.fromisoformat(raw))
        except ValueError:
            continue
    return days


def is_available(service_id: str, when: datetime,
                 exclude_id: int | None = None) -> bool:
    """Свободно ли время: и в Dikidi, и с учётом наших необработанных заявок.

    exclude_id — не считать занятой эту заявку (проверка своей же брони).
    """
    if when not in free_times(service_id, when.date()):
        return False

    import db as _db
    for b_start, b_end in _db.busy_intervals(
            datetime.combine(when.date(), datetime.min.time()), exclude_id=exclude_id):
        if when < b_end and when + timedelta(minutes=1) > b_start:
            return False
    return True
