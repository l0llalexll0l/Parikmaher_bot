"""Telegram Business: бот видит личку мастера и отвечает от её имени.

Как устроено:
  * мастер подключает бота в Telegram Business -> «Автоматизация чатов»
  * бот получает update business_connection (id связи) и business_message
  * все входящие сообщения клиентов складываются в таблицу biz
  * воркер раз в 15 секунд ищет диалоги, где последнее слово за клиентом и
    с тех пор прошло SILENCE_MIN минут -> отвечает
  * если мастер ответила сама, её сообщение тоже попадает в biz (role='out'),
    и бот в этом диалоге молчит

Проверено: aiogram 3.15 умеет business_message и business_connection_id.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from pathlib import Path

import requests
from aiogram.exceptions import TelegramBadRequest

import config
import db
import biz_booking as bbook
import dikidi_public
import guard

log = logging.getLogger("maria-bot.business")

CONN_FILE = Path(__file__).with_name("business.txt")

# сколько минут тишины мастера ждём перед ответом бота
SILENCE_MIN = config.BUSINESS_SILENCE_MIN
# максимум автоответов одному чату в сутки
DAILY_LIMIT = config.BUSINESS_DAILY_LIMIT
# как часто проверять очередь
TICK_SEC = 15

SCHEMA = """
CREATE TABLE IF NOT EXISTS biz (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    conn_id   TEXT,
    chat_id   INTEGER NOT NULL,
    role      TEXT NOT NULL,          -- in | out | bot
    text      TEXT,
    ts        REAL NOT NULL,
    handled   INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_biz_chat ON biz(chat_id, ts);
"""

PROMPT = f"""Ты — ассистент мастера {config.MASTER_NAME}, парикмахера-колориста.
Отвечаешь клиентам в переписке от имени мастера, пока она занята с клиентом.

Правила:
- Пиши коротко, 1-3 предложения, по-человечески, без канцелярита.
- НИКОГДА не повторяй одну и ту же мысль или фразу дважды. Сказал один раз — всё.
- Здоровайся ТОЛЬКО в самом первом сообщении диалога. Если переписка уже идёт —
  НИКАКИХ «здравствуйте», «добрый день», «доброго времени». Сразу по делу.
- Не повторяй то, что уже сказал. Не задавай дважды один вопрос.
- НЕ ВЫДУМЫВАЙ УСЛУГИ, ЦЕНЫ И ВРЕМЯ. Называй ТОЛЬКО то, что есть в списке ниже,
  слово в слово. Если услуги нет в списке — коротко и один раз скажи, что такой
  услуги сейчас нет в прайсе, и мастер уточнит детали. Никогда не называй цену,
  которой нет в списке, и не добавляй «уточнит детали» больше одного раза за ответ.
- Если спрашивают цену — процитируй строку из списка ниже, ничего не добавляя.
- Адрес: {config.ADDRESS}. Онлайн-запись: {config.DIKIDI_URL}
- Услуги и цены:
{{services}}
- Если спрашивают про свободное время — скажи, что мастер подтвердит и уточнит, и попроси удобный день.
- Если клиент спрашивает про СВОЮ запись (когда я записана, напомни время, проверь запись, запись не сохранилась) —
  НЕ предлагай записаться заново и НЕ называй цены. Вежливо скажи: проверить запись можно на сайте записи
  ({config.DIKIDI_URL}), и мастер ответит лично, как освободится. Акции не придумывай.
- Если вопрос не по теме или сложный — один раз скажи, что мастер ответит лично, как освободится.
- Не обещай скидок и не придумывай акции.
"""

GREETING_RE = re.compile(
    r"^\s*(здравствуйте|здравствуй|добрый день|добрый вечер|доброе утро|"
    r"доброго времени суток|привет|приветствую)[!,.\s—-]*",
    re.IGNORECASE)

# Вопросы про СУЩЕСТВУЮЩУЮ запись клиента (не «записаться заново»)
BOOKING_CHECK_RE = re.compile(
    r"(напомни|когда я записана|во сколько я (?:у тебя )?(?:должна|должен|записана|быть)|"
    r"моя запись|мою запись|провер(?:ь|ить) запис|записывалась|записывался|я записана|я записалась|я записался|"
    r"что с (?:моей )?записью|запись (?:пропала|не сохранилась|не отображается)|не сохран|ничего не сохран|"
    r"перезаписаться на|запись есть)",
    re.IGNORECASE)


def booking_check_reply(text: str) -> str | None:
    """Клиент спрашивает про свою запись: бот не знает её (записи приватные).

    Вежливо направляем на сайт записи и обещаем ответ мастера. Возвращает
    готовый ответ или None, если вопрос про запись не про это.
    """
    low = (text or "").lower()
    # «записаться заново/хочу записаться» — это новая запись, её ведёт bbook
    if re.search(r"(хочу записаться|можно записаться|запишите меня|как записаться|хотел(?:а)? бы записаться)", low):
        return None
    if not BOOKING_CHECK_RE.search(low):
        return None
    return (
        f"Проверить запись можно на сайте записи: {config.DIKIDI_URL} 🙂 "
        f"{config.MASTER_NAME} сейчас с клиентом и ответит вам лично, как только освободится. "
        f"Если нужно что-то ещё — пишите!"
    )


def save_connection(conn_id: str, user_id: int) -> None:
    CONN_FILE.write_text(f"{conn_id}\n{user_id}\n", encoding="utf-8")
    log.info("business подключён: conn=%s user=%s", conn_id[:16], user_id)


def load_connection() -> tuple[str, int]:
    if not CONN_FILE.exists():
        return "", 0
    parts = CONN_FILE.read_text(encoding="utf-8").split("\n")
    if len(parts) < 2:
        return "", 0
    return parts[0].strip(), int(parts[1].strip() or 0)


def owner_id() -> int:
    """id мастера, которому принадлежит бизнес-связь."""
    return load_connection()[1]


def remember_owner(conn_id: str, user_id: int) -> None:
    """Дописывает владельца, не теряя уже сохранённый conn_id."""
    if user_id:
        save_connection(conn_id, user_id)


def log_message(conn_id: str, chat_id: int, role: str, text: str) -> None:
    db.init_biz()
    with db.connect() as c:
        c.execute("INSERT INTO biz (conn_id, chat_id, role, text, ts) VALUES (?,?,?,?,?)",
                  (conn_id, chat_id, role, text, time.time()))


def pending_chats(silence_sec: int) -> list[dict]:
    """Чаты, где клиент что-то спросил и мастер молчит дольше silence_sec.

    Берём не «последнее сообщение», а все входящие с момента нашего последнего
    ответа. Так GIF или «спасибо» после вопроса не съедают сам вопрос.
    """
    db.init_biz()
    now = time.time()
    with db.connect() as c:
        rows = c.execute(
            """SELECT chat_id, role, text, ts, conn_id, handled FROM biz ORDER BY ts DESC LIMIT 600"""
        ).fetchall()

    by_chat: dict[int, list] = {}
    for r in rows:
        by_chat.setdefault(r["chat_id"], []).append(r)

    result: list[dict] = []
    for chat_id, msgs in by_chat.items():
        msgs.reverse()  # от старых к новым

        # граница — последний наш ответ/реплика мастера
        start = 0
        for i in range(len(msgs) - 1, -1, -1):
            if msgs[i]["role"] in ("bot", "out"):
                start = i + 1
                break

        unanswered = [m for m in msgs[start:] if m["role"] == "in" and not m["handled"]]
        if not unanswered:
            continue

        # сам вопрос — все неотвеченные тексты, без медиа и благодарностей
        texts = [m["text"] for m in unanswered
                 if m["text"] and not should_skip(m["text"])]
        if not texts:
            continue

        last_ts = unanswered[-1]["ts"]

        # Диалоговый режим: если бот уже ведёт этот чат (его реплика перед
        # текущим вопросом), не ждём задержку — отвечаем сразу, как живой человек.
        bot_talking = start > 0 and msgs[start - 1]["role"] == "bot"
        wait = 0 if bot_talking else silence_sec

        if now - last_ts < wait:
            continue

        result.append({"chat_id": chat_id,
                       "text": " ".join(texts),
                       "conn_id": unanswered[-1]["conn_id"] or "",
                       "bot_talking": bot_talking})
    return result


def mark_answered(chat_id: int) -> None:
    """Помечает все сообщения чата обработанными (мы на них ответили)."""
    with db.connect() as c:
        c.execute("UPDATE biz SET handled = 1 WHERE chat_id = ?", (chat_id,))


def mark_backlog_done(older_than_sec: int = 1800) -> int:
    """При старте закрываем только СТАРУЮ переписку.

    Telegram при перезапуске присылает накопленные business-сообщения.
    Свежие (моложе older_than_sec) оставляем живыми — на них бот ответит.
    """
    db.init_biz()
    cutoff = time.time() - older_than_sec
    with db.connect() as c:
        cur = c.execute("UPDATE biz SET handled = 1 WHERE handled = 0 AND ts < ?", (cutoff,))
        return cur.rowcount


def bot_answers_today(chat_id: int) -> int:
    """Сколько раз бот уже отвечал в этот чат за сутки."""
    db.init_biz()
    since = time.time() - 24 * 3600
    with db.connect() as c:
        row = c.execute(
            "SELECT COUNT(*) FROM biz WHERE chat_id = ? AND role = 'bot' AND ts >= ?",
            (chat_id, since)).fetchone()
    return int(row[0]) if row else 0



def should_skip(text: str) -> bool:
    """Короткие благодарности и медиа без текста не требуют ответа."""
    low = (text or "").strip().lower()
    if low in {"спасибо", "спс", "благодарю", "ок", "окей", "хорошо", "👌", "🙏"}:
        return True
    return low == "[медиа]"


def services_block() -> str:
    """Реальные услуги из Dikidi; если Dikidi недоступен — статический список."""
    try:
        svc = dikidi_public.services()
        if svc:
            lines = [f"- {s['title']} — {s['cost']:.0f} BYN, {s['time']} мин"
                     for s in svc.values()]
            return "\n".join(lines)
    except Exception:
        log.exception("dikidi недоступен, беру статический список")
    return "\n".join(f"- {s['title']} — {s['price']} BYN, {s['dur']} мин"
                      for s in config.SERVICES)


def ask_ollama(text: str, history: list[str]) -> str:
    """Короткий ответ через локальную модель. Пустая строка, если не вышло."""
    system = PROMPT.replace("{services}", services_block())
    convo = "\n".join(history[-6:])
    prompt = f"Переписка:\n{convo}\n\nКлиент: {text}\n\nОтветь клиенту."
    try:
        r = requests.post(
            "http://localhost:11434/api/generate",
            json={"model": config.OLLAMA_MODEL, "prompt": prompt, "system": system,
                  "stream": False, "keep_alive": "12h",
                  "options": {"temperature": 0.4, "num_predict": 160}},
            timeout=45,
        )
        return (r.json().get("response") or "").strip()
    except Exception:
        log.exception("ollama недоступна")
        return ""


def fallback_reply(text: str) -> str:
    """Ответ без модели: просто и честно."""
    low = (text or "").lower()
    if any(w in low for w in ("цена", "сколько", "стоит", "стоимость")):
        top = ", ".join(f"{s['title']} — {s['price']} BYN" for s in config.SERVICES[:4])
        return f"Здравствуйте! Стрижки: {top}. {config.MASTER_NAME} уточнит детали."
    if any(w in low for w in ("где", "адрес", "как добраться")):
        return f"Здравствуйте! Мы на {config.ADDRESS}. Записаться: {config.DIKIDI_URL}"
    if any(w in low for w in ("время", "когда", "окно", "запис")):
        return (f"Здравствуйте! {config.MASTER_NAME} сейчас с клиентом, ответит чуть позже. "
                f"Напишите удобный день — подберём время. Или запишитесь сами: {config.DIKIDI_URL}")
    return (f"Здравствуйте! {config.MASTER_NAME} сейчас занята и ответит, как освободится. "
            f"Если хотите записаться — {config.DIKIDI_URL}")


def history(chat_id: int, limit: int = 8) -> list[str]:
    db.init_biz()
    with db.connect() as c:
        rows = c.execute(
            "SELECT role, text FROM biz WHERE chat_id = ? ORDER BY ts DESC LIMIT ?",
            (chat_id, limit)).fetchall()
    out = []
    for r in reversed(rows):
        who = "Клиент" if r["role"] == "in" else "Мастер"
        out.append(f"{who}: {r['text']}")
    return out


def clean_reply(reply: str, ongoing: bool) -> str:
    """Убирает повторное приветствие и лишние кавычки/маркеры."""
    text = (reply or "").strip()
    text = text.strip('"“”')
    if ongoing:
        stripped = GREETING_RE.sub("", text, count=1).strip()
        if stripped:
            stripped = stripped[0].upper() + stripped[1:] if stripped else stripped
            text = stripped
    return text


def dedupe_reply(reply: str) -> str:
    """Убирает повторяющиеся фразы из ответа модели.

    Два приёма:
      1. «<Мастер> уточнит детали» не встречается больше одного раза.
      2. Целиком повторяющиеся предложения (нормализованные) выкидываются.
    """
    if not reply:
        return reply

    # 1) «Мария уточнит детали» > 1 раза: оставляем первое, вырезаем остальные
    phrase = f"{config.MASTER_NAME} уточнит детали"
    low = reply.lower()
    hits = [m.start() for m in re.finditer(re.escape(phrase.lower()), low)]
    if len(hits) > 1:
        for idx in sorted(hits[1:], reverse=True):
            start = idx
            while start > 0 and reply[start - 1] == " ":
                start -= 1
            if start > 0 and reply[start - 1] in ",.:;":
                start -= 1
            reply = reply[:start] + reply[idx + len(phrase):]
        # починить двойные пробелы/точки на стыках
        reply = re.sub(r"\s{2,}", " ", reply)
        reply = re.sub(r"\.\.+", ".", reply)
        reply = re.sub(r"[,\s]+\.", ".", reply)

    # 2) повторяющиеся предложения
    parts = re.split(r"(?<=[.!?])\s+", reply)
    seen: list[str] = []
    out: list[str] = []
    for p in parts:
        norm = re.sub(r"[^a-zа-яё0-9 ]", "", p.lower()).strip()
        if norm and norm in seen:
            continue
        seen.append(norm)
        out.append(p)
    return " ".join(out).strip()


async def worker(bot) -> None:
    """Отвечает там, где мастер молчит дольше настроенного времени."""
    while True:
        try:
            # настройки берём из БД: их меняют кнопками в боте
            enabled = db.get_setting("enabled", "1") == "1"
            silence = int(db.get_setting("silence_min", str(SILENCE_MIN)))
            if enabled:
                for row in pending_chats(silence * 60):
                    chat_id = row["chat_id"]
                    text = row["text"]
                    conn = row["conn_id"]
                    if bot_answers_today(chat_id) >= DAILY_LIMIT:
                        log.info("лимит автоответов в чат %s исчерпан", chat_id)
                        mark_answered(chat_id)
                        continue

                    # главный фильтр: лезем только в клиентские вопросы
                    answer, why = guard.should_answer(chat_id, text)
                    if not answer:
                        log.info("пропускаю чат %s (%s): %s", chat_id, why, text[:40])
                        mark_answered(chat_id)
                        continue
                    # вопрос про СУЩЕСТВУЮЩУЮ запись — модель тут не нужна,
                    # у бота нет доступа к записям (API Dikidi закрыт)
                    booking_check = booking_check_reply(text)
                    if booking_check:
                        reply = booking_check
                        services_kb = None
                        log.info("вопрос про запись в %s: отвечаю шаблоном", chat_id)
                    else:
                        reply = ask_ollama(text, history(chat_id)) or fallback_reply(text)
                        reply = clean_reply(reply, row["bot_talking"])
                        reply = dedupe_reply(reply)
                        # клиент просит записаться — вместо текста кидаем кнопки
                        services_kb = None
                        if bbook.has_intent(text, in_dialog=row["bot_talking"]):
                            services_kb = bbook.kb_services(text)
                            names = [b.text for row_ in services_kb.inline_keyboard for b in row_]
                            if len(names) == 1:
                                sid = services_kb.inline_keyboard[0][0].callback_data.split(":", 1)[1]
                                bbook.set_state(chat_id, {"service": sid, "step": "day"})
                                reply = bbook.greeting_card(sid)
                                services_kb = bbook.kb_days(sid)
                            else:
                                reply = "Уточните услугу — покажу свободное время:"
                                bbook.set_state(chat_id, {"step": "service", "query": text[:200]})
                    try:
                        await bot.send_message(chat_id, reply, business_connection_id=conn,
                                               reply_markup=services_kb)
                    except TelegramBadRequest as e:
                        # чат больше не пир этой связи (старая переписка/отключён)
                        log.warning("не могу ответить в %s: %s", chat_id, e.message[:60])
                        mark_answered(chat_id)
                        continue
                    log_message(conn, chat_id, "bot", reply)
                    mark_answered(chat_id)
                    log.info("авто-ответ в бизнес-чат %s", chat_id)
        except Exception:
            log.exception("сбой бизнес-воркера")
        await asyncio.sleep(TICK_SEC)
