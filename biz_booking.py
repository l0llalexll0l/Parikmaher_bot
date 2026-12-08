"""Запись прямо в переписке: клиент пишет «хочу записаться» — бот кидает кнопки.

Работает в Telegram Business, где бот отвечает от имени мастера.
Состояние мини-диалога храним в таблице settings (ключ bs:<chat_id>),
чтобы не зависеть от FSM в business-чатах.

Шаги: услуга -> день -> время -> имя -> телефон -> заявка мастеру.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime, timedelta

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import config
import db
import dikidi_public as dik

log = logging.getLogger("maria-bot.biz_booking")

INTENT_RE = re.compile(
    r"(запис|запиш|записк|хочу прийти|можно к вам|свободн\w* (?:время|окн|мест|слот)|\bокн\w*|окошк|ближайш\w*|когда можно|когда у вас|есть ли время|во сколько можно|талончик)",
    re.I)

# клиент называет день/время в ответ — тоже считаем намерением записаться
WHEN_RE = re.compile(
    r"(понедельник|вторник|сред[ауы]|четверг|пятниц|суббот|воскрес|сегодня|завтра|послезавтра|"
    r"\b\d{1,2}[:.]\d{2}\b|\b\d{1,2}\s*час)\w*", re.I)

STEP_NAME, STEP_PHONE, STEP_CONFIRM = "name", "phone", "confirm"


def key(chat_id: int) -> str:
    return f"bs:{chat_id}"


def get_state(chat_id: int) -> dict:
    try:
        return json.loads(db.get_setting(key(chat_id), "{}"))
    except Exception:
        return {}


def set_state(chat_id: int, state: dict) -> None:
    db.set_setting(key(chat_id), json.dumps(state, ensure_ascii=False))


def clear_state(chat_id: int) -> None:
    db.set_setting(key(chat_id), "{}")


def has_intent(text: str, in_dialog: bool = False) -> bool:
    if INTENT_RE.search(text or ""):
        return True
    # если бот уже ведёт диалог и клиент называет день/время — это про запись
    return in_dialog and bool(WHEN_RE.search(text or ""))


def conn_for(chat_id: int) -> str:
    """id бизнес-связи для чата (из последнего сообщения)."""
    db.init_biz()
    with db.connect() as c:
        row = c.execute(
            "SELECT conn_id FROM biz WHERE chat_id = ? AND conn_id != '' "
            "ORDER BY ts DESC LIMIT 1", (chat_id,)).fetchone()
    if row and row["conn_id"]:
        return row["conn_id"]
    return db.get_setting("conn_id", "")


# ---------------------------------------------------------------- клавиатуры

def kb_services(query: str = "") -> InlineKeyboardMarkup:
    """Кнопки услуг. Если в вопросе есть «окрашивание» — показываем только окрашивания."""
    svc = dik.services()
    q = (query or "").lower()
    only = None
    if "окраш" in q or "корни" in q or "цвет" in q:
        only = "окраш"
    elif "стриж" in q or "подстрич" in q:
        only = "стриж"
    elif "кератин" in q or "ботокс" in q:
        only = "кератин"

    items = []
    for sid, s in svc.items():
        title = s["title"].lower()
        if only and only not in title:
            continue
        items.append((sid, s))
    if not items:
        items = list(svc.items())

    rows = [[InlineKeyboardButton(
        text=f"{s['title']} · {s['cost']:.0f} BYN",
        callback_data=f"bsvc:{sid}")] for sid, s in items[:8]]
    if not rows:
        rows.append([InlineKeyboardButton(text="Открыть запись", url=config.DIKIDI_URL)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def set_intent(chat_id: int, query: str) -> None:
    """Запомнили намерение записаться — отправим кнопки после паузы мастера."""
    set_state(chat_id, {"step": "intent", "query": query[:200]})


def pending_intent(chat_id: int) -> str | None:
    state = get_state(chat_id)
    if state.get("step") == "intent":
        return state.get("query", "")
    return None


def kb_days(service_id: str) -> InlineKeyboardMarkup:
    days = dik.free_days(service_id)
    rows, row = [], []
    for d in days[:8]:
        label = f"{d.day:02d}.{d.month:02d} {['Пн','Вт','Ср','Чт','Пт','Сб','Вс'][d.weekday()]}"
        row.append(InlineKeyboardButton(text=label,
                                        callback_data=f"bday:{service_id}:{d.isoformat()}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_times(service_id: str, times: list[datetime]) -> InlineKeyboardMarkup:
    rows, row = [], []
    for dt in times[:12]:
        row.append(InlineKeyboardButton(text=dt.strftime("%H:%M"),
                                        callback_data=f"btime:{service_id}:{dt.strftime('%Y-%m-%dT%H:%M')}"))
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_confirm() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Всё верно", callback_data="bok")],
        [InlineKeyboardButton(text="Отмена", callback_data="bcancel")],
    ])


def greeting_card(service_id: str) -> str:
    svc = dik.find_service(service_id) or {}
    return (f"<b>{svc.get('title', '')}</b> — {svc.get('cost', 0):.0f} BYN, "
            f"{svc.get('time', 0)} мин\n\nНа какой день вам удобно?")


WEEKDAY_WORDS = {
    "понедельник": 0, "вторник": 1, "сред": 2, "четверг": 3,
    "пятниц": 4, "суббот": 5, "воскрес": 6,
}


def match_day(text: str, service_id: str) -> date | None:
    """Понимает «четверг», «завтра», «12.12» и сверяет со свободными днями."""
    low = (text or "").lower()
    days = dik.free_days(service_id)
    if not days:
        return None
    today = date.today()

    if "послезавтра" in low:
        target = today + timedelta(days=2)
        return target if target in days else None
    elif "завтра" in low:
        target = today + timedelta(days=1)
        return target if target in days else None
    elif "сегодня" in low:
        return today if today in days else None

    # день недели: берём ПЕРВЫЙ свободный день с таким днём недели.
    # Если сегодня вторник и клиент говорит «вторник» — это следующий вторник,
    # а если он занят, ищем дальше по календарю свободных дней.
    for word, wd in WEEKDAY_WORDS.items():
        if word in low:
            same = [d for d in days if d.weekday() == wd and d > today]
            return same[0] if same else None

    # «12.12» / «12.12» — дата числом
    m = re.search(r"\b(\d{1,2})[.\-/](\d{1,2})\b", low)
    if m:
        d, mo = int(m.group(1)), int(m.group(2))
        try:
            target = date(today.year, mo, d)
        except ValueError:
            return None
        return target if target in days else None

    return None


def match_time(text: str, times: list[datetime]) -> datetime | None:
    """Понимает «в 14:00», «в 14», «к 15 часам»."""
    low = (text or "").lower()
    m = re.search(r"\b(\d{1,2})[:.]\s?(\d{2})\b", low)
    hour = minute = None
    if m:
        hour, minute = int(m.group(1)), int(m.group(2))
    else:
        m2 = re.search(r"\b(\d{1,2})\s*(?:час|ч)\b", low)
        if m2:
            hour, minute = int(m2.group(1)), 0
    if hour is None:
        return None
    for dt in times:
        if dt.hour == hour and abs(dt.minute - minute) <= 15:
            return dt
    return None
