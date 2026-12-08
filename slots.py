"""Расчёт свободных окон.

Главный принцип: слоты считает КОД, а не нейросеть.
Модель (если её подключим) только понимает «хочу в субботу подстричься» —
сами окна берутся отсюда.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import config
import db


def _day_bounds(day: date) -> tuple[datetime, datetime] | None:
    hours = config.WORK_HOURS.get(day.weekday())
    if not hours:
        return None
    open_h, close_h = hours
    return (datetime.combine(day, datetime.min.time()).replace(hour=open_h),
            datetime.combine(day, datetime.min.time()).replace(hour=close_h))


def free_slots(day: date, dur_min: int) -> list[datetime]:
    """Свободные старты под услугу длительностью dur_min в указанный день."""
    bounds = _day_bounds(day)
    if not bounds:
        return []
    open_dt, close_dt = bounds
    now = datetime.now()
    earliest = now + timedelta(minutes=config.MIN_LEAD_MIN)

    busy = db.busy_intervals(datetime.combine(day, datetime.min.time()))
    step = timedelta(minutes=config.SLOT_STEP)
    need = timedelta(minutes=dur_min + config.BUFFER_AFTER)

    slots: list[datetime] = []
    cursor = open_dt
    while cursor + need <= close_dt + timedelta(minutes=config.BUFFER_AFTER):
        end = cursor + need
        if cursor >= earliest and not any(cursor < b_end and end > b_start for b_start, b_end in busy):
            slots.append(cursor)
        cursor += step
    return slots


def request_grid(day: date, dur_min: int) -> list[datetime]:
    """Сетка желаемого времени БЕЗ проверки занятости.

    Используется в режиме "request": бот не знает реальный график и не обещает,
    что окно свободно — просто даёт выбрать удобное время, мастер подтвердит.
    """
    bounds = _day_bounds(day)
    if not bounds:
        return []
    open_dt, close_dt = bounds
    now = datetime.now()
    earliest = now + timedelta(minutes=config.MIN_LEAD_MIN)
    step = timedelta(minutes=config.SLOT_STEP)
    need = timedelta(minutes=dur_min)

    out: list[datetime] = []
    cursor = open_dt
    while cursor + need <= close_dt:
        if cursor >= earliest:
            out.append(cursor)
        cursor += step
    return out


def request_days(dur_min: int, days_ahead: int | None = None) -> list[date]:
    """Рабочие дни для режима заявки (без проверки занятости)."""
    days_ahead = days_ahead or config.DAYS_AHEAD
    today = date.today()
    return [today + timedelta(days=i) for i in range(days_ahead)
            if request_grid(today + timedelta(days=i), dur_min)]


def available_days(dur_min: int, days_ahead: int | None = None) -> list[date]:
    """Дни, в которые есть хотя бы одно окно."""
    days_ahead = days_ahead or config.DAYS_AHEAD
    today = date.today()
    out = []
    for i in range(days_ahead):
        d = today + timedelta(days=i)
        if free_slots(d, dur_min):
            out.append(d)
    return out


WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
MONTHS = ["", "января", "февраля", "марта", "апреля", "мая", "июня",
          "июля", "августа", "сентября", "октября", "ноября", "декабря"]


def fmt_day(d: date) -> str:
    today = date.today()
    if d == today:
        return "сегодня"
    if d == today + timedelta(days=1):
        return "завтра"
    return f"{WEEKDAYS[d.weekday()]}, {d.day} {MONTHS[d.month]}"


def fmt_slot(dt: datetime) -> str:
    return dt.strftime("%H:%M")


def fmt_price(svc: dict) -> str:
    hours = svc["dur"] / 60
    h = f"{hours:g} ч"
    return f"{svc['price']} BYN · {h}"
