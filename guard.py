"""Фильтр «клиент или друг» — чтобы бот не лез в личную переписку мастера.

Проблема: бот видит всю личку в Telegram Business. Если подруга напишет
«привет, дорогая», бот ответит «здравствуйте, выберите услугу» — это кринж.

Решение: три уровня.
  1. Явно клиентское  -> отвечаем
  2. Явно личное      -> молчим навсегда
  3. Непонятно        -> молчим (безопаснее промолчать, чем ответить не то)

Плюс белый список чатов: тем, кого мастер пометила как клиентов,
бот отвечает всегда. И чёрный — где молчит всегда.
"""
from __future__ import annotations

import logging
import re

import db

log = logging.getLogger("maria-bot.guard")

# --- клиентские признаки: запрос услуги, цены, времени, адреса
CLIENT_RE = re.compile(
    r"(запис|запиш|записк|стриж|подстриг|подстрич|пострич|окрас|окраш|корни|"
    r"мелирован|балаяж|тонирован|кератин|ботокс|укладк|пломбир|"
    r"цены|цена|стоимость|сколько стоит|сколько будет|прайс|прейскурант|"
    r"адрес|где наход|как добраться|как доехать|метро|турауск|"
    r"свободное окно|свободные окна|свободный слот|есть свободн|когда свободн|"
    r"окошк|окна|есть окно|слот|можно к вам|к вам записан|"
    r"во сколько|на когда|есть время|время есть|на сегодня|на завтра|"
    r"отмен|перенес|перезапис|перенос|"
    r"сколько длится|как долго|покрасить|покрыть|исправ|исправлен)", re.I)

# --- явно личное: обращения, эмоции, болтовня, разговоры про самого бота
PERSONAL_RE = re.compile(
    r"(подруг|подружк|дорог|солнышк|зая|зайк|котик|киса|милая|родная|дорого|"
    r"любимая|красотк|малышк|девочк|лощар|"
    r"как дела|как ты|как жизнь|как настроен|чё делаешь|что делаешь|"
    r"ты где|ты чё|ты чего|ты как|ты не спишь|спишь|"
    r"поздравля|с днём|с днём рожден|с праздник|с новым год|"
    r"ахах|хаха|хах|лол|ору|жесть|капец|пипец|бля|блин|"
    r"😘|😍|💋|❤️|♥️|😹|😂|🤣|😭|🥰|"
    r"хз|похуй|похрен|триггер|среагир|догадк|дурак|дура|дебил|мудак|"
    r"скрин|заскрин|это бот|бот установлен|какой бот|какой у тебя бот|приписк|"
    r"нахуеверт|пздц|охуев|хуев|зачем этот|для чего этот|конкретик|лоял|"
    r"свободное время|в свободное время|чем занимаешьс|как проводишь|проводишь (выходные|досуг)|"
    r"как отдыхаешь|отдыхаешь от|увлекаешьс|хобби|любишь делать|любишь заниматься|досуг)", re.I)

# --- «привет» отдельно: и клиенты, и друзья так начинают
GREETING_ONLY_RE = re.compile(
    r"^\s*(привет|приветик|приветствую|здравствуй|здравствуйте|здраст|хай|"
    r"добрый день|доброе утро|добрый вечер|доброй ночи)[!.,\s)]*$", re.I)


def key_black(chat_id: int) -> str:
    return f"guard_off:{chat_id}"


def key_white(chat_id: int) -> str:
    return f"guard_on:{chat_id}"


def set_mode(chat_id: int, mode: str) -> None:
    """mode: auto | always | never."""
    db.set_setting(key_black(chat_id), "0")
    db.set_setting(key_white(chat_id), "0")
    if mode == "always":
        db.set_setting(key_white(chat_id), "1")
    elif mode == "never":
        db.set_setting(key_black(chat_id), "1")


def get_mode(chat_id: int) -> str:
    if db.get_setting(key_white(chat_id), "0") == "1":
        return "always"
    if db.get_setting(key_black(chat_id), "0") == "1":
        return "never"
    return "auto"


def classify(text: str) -> str:
    """client | personal | unsure — по тексту одного сообщения."""
    t = (text or "").strip()
    if not t:
        return "unsure"

    personal = len(PERSONAL_RE.findall(t)) > 0
    client = len(CLIENT_RE.findall(t)) > 0

    # «привет» в одиночку — это не клиентский запрос
    if GREETING_ONLY_RE.match(t):
        return "personal" if not client else "client"

    if client and personal:
        # «привет, хочу стрижку» — клиент. Но разговорный вопрос раньше
        # клиентского слова («что делаешь в свободное время») — это личное.
        ci = t.find(CLIENT_RE.findall(t)[0])
        pi = t.find(PERSONAL_RE.findall(t)[0])
        if pi != -1 and (ci == -1 or pi < ci):
            return "personal"
        return "client"
    if client:
        return "client"
    if personal:
        return "personal"

    # очень короткое сообщение без признаков — скорее болтовня
    if len(t) <= 15 and "?" not in t:
        return "unsure"
    return "unsure"


def should_answer(chat_id: int, text: str) -> tuple[bool, str]:
    """Отвечать ли боту. Возвращает (решение, причина)."""
    mode = get_mode(chat_id)
    if mode == "never":
        return False, "чат в чёрном списке"
    if mode == "always":
        return True, "чат в белом списке"

    verdict = classify(text)
    if verdict == "client":
        return True, "клиентский вопрос"
    if verdict == "personal":
        return False, "похоже на личное"
    return False, "непонятно — молчим"
