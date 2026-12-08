"""Бот записи для Марии (@rovDom): реальные окна из Dikidi + Telegram Business.

Что умеет:
  * показывает РЕАЛЬНЫЕ услуги и свободное время из её страницы Dikidi
    (без логина и пароля — как обычный клиент)
  * собирает заявку: услуга → день → время → имя → телефон
  * шлёт мастеру карточку с кнопками, после её подтверждения САМ уведомляет клиента
  * напоминает клиенту за 24 часа и за 2 часа
  * в бизнес-чатах отвечает от её имени, если она молчит N минут (business.py)
  * настройки на кнопках: включить/выключить, задержка ответа, тихие часы

Запуск: .\\run.ps1
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from datetime import datetime, date, timedelta
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)

import config
import db
import dikidi_public as dik
import business
import biz_booking as bbook
import guard

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("maria-bot")


# ---------------------------------------------------------------- настройки

def load_env() -> None:
    path = Path(__file__).with_name(".env")
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


load_env()

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
MASTER_ID = os.environ.get("MASTER_ID", "").strip()
OWNER_FILE = Path(__file__).with_name("master.txt")


def master_id() -> str:
    if MASTER_ID:
        return MASTER_ID
    if OWNER_FILE.exists():
        return OWNER_FILE.read_text(encoding="utf-8").strip()
    return ""


def is_master(user_id: int) -> bool:
    mid = master_id()
    return bool(mid) and str(user_id) == mid


# --- рантайм-настройки (живут в БД, меняются кнопками)

def bot_enabled() -> bool:
    return db.get_setting("enabled", "1") == "1"


def set_enabled(value: bool) -> None:
    db.set_setting("enabled", "1" if value else "0")


def silence_min() -> int:
    return int(db.get_setting("silence_min", str(config.BUSINESS_SILENCE_MIN)))


def set_silence_min(minutes: int) -> None:
    db.set_setting("silence_min", str(max(1, min(180, minutes))))


def work_hours() -> str:
    """Расписание авто-включения: «09:00-21:00» или пусто."""
    return db.get_setting("work_hours", "")


def parse_hours(raw: str) -> tuple[int, int] | None:
    """Возвращает (минуты_от_полуночи, минуты_от_полуночи) или None."""
    m = re.match(r"^\s*(\d{1,2})[:.]?(\d{2})?\s*[-–—]\s*(\d{1,2})[:.]?(\d{2})?\s*$", raw or "")
    if not m:
        return None
    h1, m1, h2, m2 = m.groups()
    a = int(h1) * 60 + int(m1 or 0)
    b = int(h2) * 60 + int(m2 or 0)
    if not (0 <= a < 24 * 60 and 0 <= b < 24 * 60) or a == b:
        return None
    return a, b


# ---------------------------------------------------------------- клавиатуры

def kb_services() -> InlineKeyboardMarkup:
    svc = dik.services()
    rows = []
    for sid, s in svc.items():
        price = f"{s['cost']:.0f}"
        rows.append([InlineKeyboardButton(
            text=f"{s['title']} · {price} BYN",
            callback_data=f"svc:{sid}")])
    rows.append([InlineKeyboardButton(text="📅 Записаться на Dikidi самому",
                                      url=config.DIKIDI_URL)])
    if not rows:
        rows.append([InlineKeyboardButton(text="Открыть онлайн-запись",
                                          url=config.DIKIDI_URL)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_days(service_id: str) -> InlineKeyboardMarkup:
    days = dik.free_days(service_id)
    rows, row = [], []
    for d in days[:10]:
        row.append(InlineKeyboardButton(text=weekday_label(d),
                                        callback_data=f"day:{service_id}:{d.isoformat()}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text="← назад", callback_data="back:svc")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_hours(service_id: str, day: date, times: list[datetime]) -> InlineKeyboardMarkup:
    rows, row = [], []
    for dt in times[:16]:
        row.append(InlineKeyboardButton(
            text=dt.strftime("%H:%M"),
            callback_data=f"slot:{service_id}:{dt.strftime('%Y-%m-%dT%H:%M')}"))
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text="← другая дата",
                                      callback_data=f"backday:{service_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_confirm() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Всё верно, отправить", callback_data="confirm")],
        [InlineKeyboardButton(text="Отмена", callback_data="cancel_all")],
    ])


def kb_master(appt_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Записал, уведомить клиента",
                              callback_data=f"ok:{appt_id}")],
        [InlineKeyboardButton(text="❌ Не получится", callback_data=f"no:{appt_id}"),
         InlineKeyboardButton(text="📅 Журнал Dikidi", url=config.DIKIDI_JOURNAL_URL)],
    ])


def kb_settings() -> InlineKeyboardMarkup:
    on = bot_enabled()
    wh = work_hours() or "выключено"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=("🔴 Выключить бота" if on else "🟢 Включить бота"),
            callback_data="cfg:toggle")],
        [InlineKeyboardButton(text=f"⏱ Задержка ответа: {silence_min()} мин",
                              callback_data="cfg:silence")],
        [InlineKeyboardButton(text=f"🕘 Рабочие часы: {wh}", callback_data="cfg:hours")],
        [InlineKeyboardButton(text="📊 Статистика", callback_data="cfg:stats")],
    ])


WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
MONTHS = ["", "янв", "фев", "мар", "апр", "мая", "июн",
          "июл", "авг", "сен", "окт", "ноя", "дек"]


def weekday_label(d: date) -> str:
    today = date.today()
    if d == today:
        return "сегодня"
    if d == today + timedelta(days=1):
        return "завтра"
    return f"{WEEKDAYS[d.weekday()]}, {d.day} {MONTHS[d.month]}"


def fmt_when(dt: datetime) -> str:
    return f"{weekday_label(dt.date())}, {dt:%H:%M}"


# ---------------------------------------------------------------- состояния

class Booking(StatesGroup):
    service = State()
    day = State()
    slot = State()
    name = State()
    phone = State()
    confirm = State()


class Settings(StatesGroup):
    silence = State()
    hours = State()


GREETING = (
    f"Здравствуйте! Это {config.MASTER_NAME} — парикмахер-колорист.\n"
    f"{config.ADDRESS}\n\n"
    "Выберите услугу — покажу, когда есть свободное время."
)

WELCOME = f"""Привет! Я бот-помощник для записи клиентов.

<b>Что я делаю</b>
• Принимаю заявки, когда вы заняты или спите
• Показываю реальное свободное время из Dikidi
• Присылаю вам карточку заявки — одним нажатием подтверждаете
• Напоминаю клиенту за сутки и за 2 часа
• В личке отвечаю от вашего имени, если вы молчите

<b>Команды</b>
/settings — включить/выключить, задержка, рабочие часы
/chats — кому отвечать в личке, а кому молчать
/agenda — записи на 3 дня
/stats — сколько заявок пришло
/help — эта справка

<b>Как начать</b>
1. Проверьте /settings — поставьте рабочие часы
2. Подключите меня в Telegram: Настройки → Telegram Business → Автоматизация чатов → выберите этого бота
3. Проверьте /chats — знакомым поставьте 🔕, чтобы я не лез в личное

<b>Важно</b>
Я не пишу в Dikidi сам — вы ставите запись двумя кликами из карточки. Так безопаснее: ничего не сломается в вашем журнале.

Если что-то непонятно — напишите /help или спросите лично."""


def norm_phone(raw: str) -> str | None:
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 9:
        digits = "375" + digits
    elif len(digits) == 10 and digits.startswith("0"):
        digits = "375" + digits[1:]
    elif digits.startswith("80") and len(digits) == 11:
        digits = "375" + digits[2:]
    if len(digits) == 12 and digits.startswith("375"):
        return f"+{digits}"
    if len(digits) == 11 and digits.startswith("7"):
        return f"+{digits}"
    return None


async def notify_master(bot: Bot, row) -> None:
    mid = master_id()
    if not mid:
        log.warning("MASTER_ID не задан — карточка не отправлена")
        return
    svc = dik.find_service(row["service_id"]) or {}
    when = datetime.strptime(row["start_ts"], "%Y-%m-%dT%H:%M")
    text = (
        f"🎀 <b>Новая заявка</b>\n\n"
        f"<b>{row['name']}</b>, {row['phone']}\n"
        f"{svc.get('title', row['service_id'])} — {row['price']} BYN\n"
        f"🕐 {fmt_when(when)} ({when:%d.%m})\n"
    )
    if row["username"]:
        text += f"Telegram: @{row['username']}\n"
    text += ("\nСлот был свободен в Dikidi. После «Записал» бот сам "
             "проверит время и уведомит клиента.")
    try:
        await bot.send_message(int(mid), text, reply_markup=kb_master(row["id"]))
    except Exception:
        log.exception("не смог отправить карточку мастеру")


# ---------------------------------------------------------------- циклы

async def reminder_loop(bot: Bot) -> None:
    """Напоминания клиенту за сутки и за 2 часа."""
    while True:
        try:
            if bot_enabled():
                for row in db.due_reminders("24", 24 * 60):
                    svc = dik.find_service(row["service_id"]) or {}
                    when = datetime.strptime(row["start_ts"], "%Y-%m-%dT%H:%M")
                    await bot.send_message(
                        row["user_id"],
                        f"Напоминаю: завтра в {when:%H:%M} — "
                        f"{svc.get('title', 'запись')} у {config.MASTER_NAME}.\n"
                        f"{config.ADDRESS}\nЕсли планы изменились — /cancel")
                    db.mark_reminded(row["id"], "24")
                for row in db.due_reminders("2", 120):
                    svc = dik.find_service(row["service_id"]) or {}
                    when = datetime.strptime(row["start_ts"], "%Y-%m-%dT%H:%M")
                    await bot.send_message(
                        row["user_id"],
                        f"Через 2 часа жду вас в {when:%H:%M} — "
                        f"{svc.get('title', 'запись')}.\n{config.ADDRESS}")
                    db.mark_reminded(row["id"], "2")
        except Exception:
            log.exception("сбой в напоминаниях")
        await asyncio.sleep(60)


async def schedule_loop(bot: Bot) -> None:
    """Авто-включение/выключение по рабочим часам."""
    last = None
    while True:
        try:
            wh = work_hours()
            if wh:
                parsed = parse_hours(wh)
                if parsed:
                    start, end = parsed
                    now = datetime.now()
                    mins = now.hour * 60 + now.minute
                    if start <= end:
                        inside = start <= mins < end
                    else:  # окно через полночь
                        inside = mins >= start or mins < end

                    if inside != last:
                        log.info("рабочие часы %s: сейчас %s -> бот %s", wh,
                                 now.strftime("%H:%M"), "вкл" if inside else "выкл")
                        last = inside
                    if inside and not bot_enabled():
                        set_enabled(True)
                        log.info("авто-включение по расписанию")
                    elif not inside and bot_enabled():
                        set_enabled(False)
                        log.info("авто-выключение по расписанию")
        except Exception:
            log.exception("сбой расписания")
        await asyncio.sleep(60)


async def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN не задан — возьмите токен у @BotFather и положите в .env")

    db.init_db()
    db.init_biz()
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())

    @dp.errors()
    async def on_error(event) -> bool:
        """Любая ошибка не должна оставлять клиента с вечным «крутится»."""
        log.exception("ошибка обработки", exc_info=event.exception)
        upd = getattr(event, "update", None)
        cb = getattr(upd, "callback_query", None)
        if cb:
            try:
                await cb.answer("Что-то пошло не так, попробуйте ещё раз")
            except Exception:
                pass
        return True

    # ---------------- клиентская часть

    @dp.message(CommandStart())
    async def on_start(message: Message, state: FSMContext) -> None:
        await state.clear()

        # первый запуск без владельца — этот человек становится мастером
        fresh_owner = False
        if not master_id():
            OWNER_FILE.write_text(str(message.from_user.id), encoding="utf-8")
            fresh_owner = True
            log.info("новый владелец бота: %s", message.from_user.id)

        if fresh_owner or (is_master(message.from_user.id) and not db.get_setting("welcome_shown", "")):
            db.set_setting("welcome_shown", "1")
            await message.answer(WELCOME)
            return

        if not bot_enabled() and not is_master(message.from_user.id):
            await message.answer("Сейчас запись через бота приостановлена. "
                                 f"Записаться можно здесь: {config.DIKIDI_URL}")
            return
        await message.answer(GREETING, reply_markup=kb_services())

    @dp.message(Command("help"))
    async def on_help(message: Message) -> None:
        text = ("/start — записаться\n"
                "/cancel — отменить заявку\n"
                f"Онлайн-запись напрямую: {config.DIKIDI_URL}")
        if is_master(message.from_user.id):
            text += ("\n\n<b>Для мастера</b>\n"
                     "/settings — включить/выключить, задержка ответа\n"
                     "/chats — кому бот отвечает в личке\n"
                     "/agenda — журнал на 3 дня\n"
                     "/stats — цифры\n"
                     "/reload — обновить прайс из Dikidi\n"
                     "/whoami — узнать свой id")
        await message.answer(text)

    @dp.message(Command("whoami"))
    async def on_whoami(message: Message) -> None:
        if not MASTER_ID:
            OWNER_FILE.write_text(str(message.from_user.id), encoding="utf-8")
        await message.answer(f"Ваш id: <code>{message.from_user.id}</code>")

    @dp.message(Command("settings"))
    async def on_settings(message: Message, state: FSMContext) -> None:
        if not is_master(message.from_user.id):
            await message.answer("Это команда для мастера 🙂")
            return
        await state.clear()
        status = "включён" if bot_enabled() else "выключен"
        await message.answer(
            f"<b>Настройки</b>\n\nБот: {status}\n"
            f"Отвечает в личке, если вы молчите: {silence_min()} мин\n"
            f"Рабочие часы: {work_hours() or 'выключено'}",
            reply_markup=kb_settings())

    @dp.callback_query(F.data == "cfg:toggle")
    async def cfg_toggle(cb: CallbackQuery) -> None:
        if not is_master(cb.from_user.id):
            await cb.answer("Только для мастера")
            return
        was = bot_enabled()
        set_enabled(not was)
        log.info("тумблер: было %s, стало %s (нажал %s)", was, bot_enabled(), cb.from_user.id)
        await cb.message.edit_text(
            f"<b>Настройки</b>\n\nБот: {'включён' if bot_enabled() else 'выключен'}\n"
            f"Отвечает в личке, если вы молчите: {silence_min()} мин\n"
            f"Рабочие часы: {work_hours() or 'выключено'}",
            reply_markup=kb_settings())
        await cb.answer("Бот включён" if bot_enabled() else "Бот выключен")

    @dp.callback_query(F.data == "cfg:hours")
    async def cfg_hours(cb: CallbackQuery, state: FSMContext) -> None:
        if not is_master(cb.from_user.id):
            await cb.answer("Только для мастера")
            return
        await state.set_state(Settings.hours)
        await cb.message.edit_text(
            "Во сколько бот работает автоматически?\n\n"
            "Напиши два времени через дефис, например:\n"
            "<code>09:00-21:00</code>\n\n"
            "В этом окне бот включён сам, вне его — выключен. "
            "Чтобы отключить расписание, напиши «выкл».")
        await cb.answer()

    @dp.message(Settings.hours)
    async def set_hours(message: Message, state: FSMContext) -> None:
        if not is_master(message.from_user.id):
            return
        raw = (message.text or "").strip()
        if raw.lower() in ("выкл", "off", "нет", "0"):
            db.set_setting("work_hours", "")
            await state.clear()
            await message.answer("Расписание выключено. Ботом управляешь вручную.",
                                 reply_markup=kb_settings())
            return
        parsed = parse_hours(raw)
        if not parsed:
            await message.answer("Не понял. Напиши как <code>09:00-21:00</code> или «выкл».")
            return
        a, b = parsed
        db.set_setting("work_hours", f"{a // 60:02d}:{a % 60:02d}-{b // 60:02d}:{b % 60:02d}")
        await state.clear()
        await message.answer(
            f"Готово. Бот работает с <b>{a // 60:02d}:{a % 60:02d}</b> "
            f"до <b>{b // 60:02d}:{b % 60:02d}</b>.",
            reply_markup=kb_settings())

    @dp.callback_query(F.data == "cfg:silence")
    async def cfg_silence(cb: CallbackQuery, state: FSMContext) -> None:
        if not is_master(cb.from_user.id):
            await cb.answer("Только для мастера")
            return
        await state.set_state(Settings.silence)
        await cb.message.edit_text(
            f"Через сколько минут отвечать клиенту, если вы молчите?\n\n"
            f"Сейчас: <b>{silence_min()} мин</b>\n\n"
            "Напишите число от 1 до 180. Например: 5")
        await cb.answer()

    @dp.message(Settings.silence)
    async def set_silence(message: Message, state: FSMContext) -> None:
        if not is_master(message.from_user.id):
            return
        raw = (message.text or "").strip()
        if not raw.isdigit() or not 1 <= int(raw) <= 180:
            await message.answer("Нужно число от 1 до 180. Попробуйте ещё раз.")
            return
        set_silence_min(int(raw))
        await state.clear()
        await message.answer(
            f"Готово: отвечаю через <b>{silence_min()} мин</b> тишины.\n\n"
            f"Бот: {'включён' if bot_enabled() else 'выключен'}",
            reply_markup=kb_settings())

    @dp.callback_query(F.data == "cfg:stats")
    async def cfg_stats(cb: CallbackQuery) -> None:
        if not is_master(cb.from_user.id):
            await cb.answer("Только для мастера")
            return
        s = db.stats()
        await cb.answer()
        await cb.message.answer(
            f"<b>Цифры</b>\n\nЗаявок всего: {s['total']}\n"
            f"Отменено: {s['cancelled']}\nАктивных: {s['alive']}")

    @dp.message(Command("chats"))
    async def on_chats(message: Message) -> None:
        """Управление чатами: кому бот отвечает, кому нет."""
        if not is_master(message.from_user.id):
            await message.answer("Это команда для мастера 🙂")
            return
        db.init_biz()
        with db.connect() as c:
            rows = c.execute(
                """SELECT chat_id, MAX(ts) AS last FROM biz WHERE role='in'
                   GROUP BY chat_id ORDER BY last DESC LIMIT 12""").fetchall()
        if not rows:
            await message.answer("Пока нет переписок.")
            return

        buttons = []
        for r in rows:
            cid = r["chat_id"]
            info = db.person(cid)
            if info["username"]:
                label = "@" + info["username"]
            elif info["name"]:
                label = info["name"]
            else:
                with db.connect() as c:
                    msg = c.execute(
                        "SELECT text FROM biz WHERE chat_id=? AND role='in' "
                        "ORDER BY ts DESC LIMIT 1", (cid,)).fetchone()
                snippet = (msg["text"] if msg else "") or ""
                label = f"«{snippet[:18]}…»" if len(snippet) > 18 else f"«{snippet}»"

            mode = guard.get_mode(cid)
            mark = {"always": "🟢", "never": "🔕"}.get(mode, "⚪")
            buttons.append([InlineKeyboardButton(
                text=f"{mark} {label[:38]}",
                callback_data=f"chat:{cid}")])

        await message.answer(
            "<b>Чаты</b>\n\n🟢 — бот всегда отвечает\n"
            "⚪ — сам решает (только клиентские вопросы)\n"
            "🔕 — бот молчит\n\nНажмите на человека, чтобы переключить:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))

    @dp.callback_query(F.data.startswith("chat:"))
    async def on_chat_toggle(cb: CallbackQuery) -> None:
        if not is_master(cb.from_user.id):
            await cb.answer("Только для мастера")
            return
        chat_id = int(cb.data.split(":", 1)[1])
        order = ["auto", "always", "never"]
        cur = guard.get_mode(chat_id)
        nxt = order[(order.index(cur) + 1) % 3]
        guard.set_mode(chat_id, nxt)
        names = {"auto": "сам решает", "always": "всегда отвечает", "never": "молчит"}
        await cb.answer(f"Теперь: {names[nxt]}")
        info = db.person(chat_id)
        who = "@" + info["username"] if info["username"] else (info["name"] or str(chat_id))
        await cb.message.answer(f"{who}: теперь <b>{names[nxt]}</b>.")

    @dp.message(Command("agenda"))
    async def on_agenda(message: Message) -> None:
        if not is_master(message.from_user.id):
            await message.answer("Это команда для мастера 🙂")
            return
        rows = db.agenda(3)
        if not rows:
            await message.answer("На ближайшие 3 дня заявок нет.")
            return
        lines = ["<b>Ближайшие 3 дня</b>"]
        for r in rows:
            svc = dik.find_service(r["service_id"]) or {}
            when = datetime.strptime(r["start_ts"], "%Y-%m-%dT%H:%M")
            lines.append(f"{fmt_when(when)} — {r['name']}, "
                         f"{svc.get('title', '')}, {r['price']} BYN")
        await message.answer("\n".join(lines))

    @dp.message(Command("stats"))
    async def on_stats(message: Message) -> None:
        if not is_master(message.from_user.id):
            await message.answer("Это команда для мастера 🙂")
            return
        s = db.stats()
        await message.answer(f"Заявок: {s['total']}\nОтменено: {s['cancelled']}\n"
                             f"Активных: {s['alive']}")

    @dp.message(Command("reload"))
    async def on_reload(message: Message) -> None:
        """Сбросить кеш прайса Dikidi: услуги/цены подтянутся заново."""
        if not is_master(message.from_user.id):
            await message.answer("Это команда для мастера 🙂")
            return
        dik.reload()
        svc = dik.services()  # сразу проверяем, что Dikidi ответил
        if not svc:
            await message.answer("Прайс сброшен, но Dikidi пока не ответил. "
                                 "Попробуйте через минуту ещё раз.")
            return
        lines = [f"Прайс обновлён: {len(svc)} услуг.", ""]
        for s in list(svc.values())[:6]:
            lines.append(f"• {s['title']} — {s['cost']:.0f} BYN, {s['time']} мин")
        if len(svc) > 6:
            lines.append(f"…и ещё {len(svc) - 6}")
        await message.answer("\n".join(lines))

    @dp.message(Command("cancel"))
    async def on_cancel(message: Message) -> None:
        rows = [r for r in db.agenda(30) if r["user_id"] == message.from_user.id]
        if not rows:
            await message.answer("Активных заявок нет.")
            return
        buttons = []
        for r in rows:
            svc = dik.find_service(r["service_id"]) or {}
            when = datetime.strptime(r["start_ts"], "%Y-%m-%dT%H:%M")
            buttons.append([InlineKeyboardButton(
                text=f"{fmt_when(when)} — {svc.get('title', '')[:20]}",
                callback_data=f"cx:{r['id']}")])
        await message.answer("Что отменить?",
                             reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))

    # ---- выбор услуги из Dikidi
    @dp.callback_query(F.data.startswith("svc:"))
    async def on_service(cb: CallbackQuery, state: FSMContext) -> None:
        sid = cb.data.split(":", 1)[1]
        svc = dik.find_service(sid)
        if not svc:
            await cb.answer("Услуга не найдена в Dikidi")
            return
        await state.update_data(service=sid)
        days = dik.free_days(sid)
        if not days:
            await cb.message.edit_text(
                f"<b>{svc['title']}</b>\n\nНа ближайшие дни свободного времени нет. "
                f"Напишите {config.MASTER_NAME} напрямую или откройте "
                f"{config.DIKIDI_URL}")
            await cb.answer()
            return
        await state.set_state(Booking.day)
        await cb.message.edit_text(
            f"<b>{svc['title']}</b> — {svc['cost']:.0f} BYN, {svc['time']} мин\n\n"
            "Когда вам удобно?",
            reply_markup=kb_days(sid))
        await cb.answer()

    @dp.callback_query(F.data == "back:svc")
    async def back_svc(cb: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await cb.message.edit_text("Выберите услугу:", reply_markup=kb_services())
        await cb.answer()

    @dp.callback_query(F.data.startswith("backday:"))
    async def back_day(cb: CallbackQuery, state: FSMContext) -> None:
        sid = cb.data.split(":", 1)[1]
        await state.set_state(Booking.day)
        await cb.message.edit_text("Выберите день:", reply_markup=kb_days(sid))
        await cb.answer()

    # ---- выбор дня
    @dp.callback_query(F.data.startswith("day:"))
    async def on_day(cb: CallbackQuery, state: FSMContext) -> None:
        _, sid, iso = cb.data.split(":", 2)
        try:
            day = date.fromisoformat(iso)
        except ValueError:
            await cb.answer("Некорректная дата")
            return
        times = dik.free_times(sid, day)
        if not times:
            await cb.answer("На этот день всё занято")
            return
        svc = dik.find_service(sid) or {}
        await state.set_state(Booking.slot)
        await cb.message.edit_text(
            f"<b>{svc.get('title', '')}</b>\n{weekday_label(day)}\n\n"
            "Свободное время:",
            reply_markup=kb_hours(sid, day, times))
        await cb.answer()

    # ---- выбор времени
    @dp.callback_query(F.data.startswith("slot:"))
    async def on_slot(cb: CallbackQuery, state: FSMContext) -> None:
        _, sid, iso = cb.data.split(":", 2)
        await state.update_data(service=sid, slot=iso)
        await state.set_state(Booking.name)
        dt = datetime.strptime(iso, "%Y-%m-%dT%H:%M")
        await cb.message.edit_text(
            f"Выбрано: <b>{fmt_when(dt)}</b>\n\nКак вас зовут?")
        await cb.answer()

    @dp.message(Booking.name)
    async def on_name(message: Message, state: FSMContext) -> None:
        name = (message.text or "").strip()
        if not 2 <= len(name) <= 40:
            await message.answer("Напишите имя, пожалуйста.")
            return
        await state.update_data(name=name)
        await state.set_state(Booking.phone)
        await message.answer(f"Приятно познакомиться, {name}! Оставьте номер телефона — "
                             f"{config.MASTER_NAME} подтвердит заявку.")

    @dp.message(Booking.phone)
    async def on_phone(message: Message, state: FSMContext) -> None:
        phone = norm_phone(message.text or "")
        if not phone:
            await message.answer("Не разобрал номер. Например: +375 29 123 45 67")
            return
        data = await state.get_data()
        svc = dik.find_service(data.get("service", "")) or {}
        dt = datetime.strptime(data.get("slot", ""), "%Y-%m-%dT%H:%M")
        await state.update_data(phone=phone)
        await state.set_state(Booking.confirm)
        await message.answer(
            f"Проверьте:\n\n<b>{svc.get('title', '')}</b>\n"
            f"📅 {fmt_when(dt)}\n💰 {svc.get('cost', 0):.0f} BYN\n"
            f"👤 {data.get('name')}, {phone}\n📍 {config.ADDRESS}\n\nВсё верно?",
            reply_markup=kb_confirm())

    @dp.callback_query(F.data == "confirm")
    async def on_confirm(cb: CallbackQuery, state: FSMContext, bot: Bot) -> None:
        data = await state.get_data()
        sid = data.get("service", "")
        svc = dik.find_service(sid)
        if not svc:
            await cb.answer("Услуга не найдена")
            return
        dt = datetime.strptime(data.get("slot", ""), "%Y-%m-%dT%H:%M")

        # перепроверяем: ещё свободно?
        if not dik.is_available(sid, dt):
            await cb.message.edit_text(
                "Увы, это время только что заняли. /start — выбрать другое.")
            await cb.answer()
            return

        appt_id = db.add_appointment(
            cb.from_user.id, cb.from_user.username or "",
            data.get("name", ""), data.get("phone", ""),
            {"id": sid, "title": svc["title"], "dur": svc["time"], "price": int(svc["cost"])},
            dt)
        row = db.get_appointment(appt_id)
        await notify_master(bot, row)
        await state.clear()
        await cb.message.edit_text(
            f"Заявка отправлена: <b>{fmt_when(dt)}</b>.\n"
            f"{config.MASTER_NAME} подтвердит, и я напишу вам. 🙂\n\n"
            f"Отменить: /cancel")
        await cb.answer("Отправлено")

    @dp.callback_query(F.data == "cancel_all")
    async def on_cancel_all(cb: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await cb.message.edit_text("Хорошо, ничего не отправляю. /start — если передумаете.")
        await cb.answer()

    # ---- мастер подтверждает
    @dp.callback_query(F.data.startswith(("ok:", "no:")))
    async def on_master_action(cb: CallbackQuery, bot: Bot) -> None:
        if not is_master(cb.from_user.id):
            await cb.answer("Это кнопки мастера")
            return
        action, raw = cb.data.split(":", 1)
        row = db.get_appointment(int(raw))
        if not row:
            await cb.answer("Заявка не найдена")
            return

        if action == "no":
            db.cancel_appointment(row["id"])
            await cb.message.edit_text(cb.message.html_text + "\n\n❌ Отклонено")
            try:
                await bot.send_message(
                    row["user_id"],
                    "К сожалению, это время не подошло. "
                    f"Напишите {config.MASTER_NAME} — подберём другое.")
            except Exception:
                pass
            await cb.answer("Отклонено")
            return

        # проверяем слот в Dikidi перед уведомлением клиента
        when = datetime.strptime(row["start_ts"], "%Y-%m-%dT%H:%M")
        svc = dik.find_service(row["service_id"]) or {}
        still_free = dik.is_available(row["service_id"], when, exclude_id=row["id"])

        with db.connect() as conn:
            conn.execute("UPDATE appointments SET status='confirmed' WHERE id=?",
                         (row["id"],))

        note = "\n\n✅ Записал"
        if still_free:
            note += " — время в Dikidi свободно"
        else:
            note += " — ⚠️ но в Dikidi этого времени уже нет!"

        await cb.message.edit_text(cb.message.html_text + note)

        # уведомляем клиента сами
        try:
            await bot.send_message(
                row["user_id"],
                f"Запись подтверждена: <b>{fmt_when(when)}</b>\n"
                f"{svc.get('title', '')} — {row['price']} BYN\n"
                f"📍 {config.ADDRESS}\n\n"
                "Напомню за день и за 2 часа. Отменить: /cancel")
        except Exception:
            log.exception("не смог уведомить клиента")

        await cb.answer("Готово, клиент уведомлён" if still_free else "Записал, но слот занят!")

    @dp.callback_query(F.data.startswith("cx:"))
    async def on_client_cancel(cb: CallbackQuery, bot: Bot) -> None:
        appt_id = int(cb.data.split(":", 1)[1])
        row = db.get_appointment(appt_id)
        if not row or row["user_id"] != cb.from_user.id:
            await cb.answer("Не нашли такую заявку")
            return
        db.cancel_appointment(appt_id)
        await cb.message.edit_text("Заявка отменена. Спасибо, что предупредили!")
        try:
            mid = master_id()
            if mid:
                when = datetime.strptime(row["start_ts"], "%Y-%m-%dT%H:%M")
                await bot.send_message(int(mid),
                                       f"⚠️ {row['name']} отменил(а) заявку "
                                       f"{fmt_when(when)}")
        except Exception:
            pass
        await cb.answer()

    @dp.message()
    async def on_other(message: Message) -> None:
        await message.answer("Я понимаю кнопки. /start — записаться, /help — помощь.")

    # ---------------- запись прямо в переписке (Business) ----------------

    @dp.callback_query(F.data.startswith("bsvc:"))
    async def bsvc(cb: CallbackQuery) -> None:
        sid = cb.data.split(":", 1)[1]
        conn = bbook.conn_for(cb.message.chat.id)
        svc = dik.find_service(sid)
        if not svc or not conn:
            await cb.answer("Не смог открыть запись")
            return
        bbook.set_state(cb.message.chat.id, {"service": sid, "step": "day"})
        await bot.send_message(cb.message.chat.id, bbook.greeting_card(sid),
                               business_connection_id=conn,
                               reply_markup=bbook.kb_days(sid))
        await cb.answer()

    @dp.callback_query(F.data.startswith("bday:"))
    async def bday(cb: CallbackQuery) -> None:
        _, sid, iso = cb.data.split(":", 2)
        chat_id = cb.message.chat.id
        conn = bbook.conn_for(chat_id)
        day = date.fromisoformat(iso)
        times = dik.free_times(sid, day)
        if not times:
            await cb.answer("На этот день всё занято")
            return
        bbook.set_state(chat_id, {"service": sid, "step": "time"})
        await bot.send_message(
            chat_id, f"{day.day:02d}.{day.month:02d}. Свободное время:",
            business_connection_id=conn, reply_markup=bbook.kb_times(sid, times))
        await cb.answer()

    @dp.callback_query(F.data.startswith("btime:"))
    async def btime(cb: CallbackQuery) -> None:
        _, sid, iso = cb.data.split(":", 2)
        chat_id = cb.message.chat.id
        conn = bbook.conn_for(chat_id)
        dt = datetime.strptime(iso, "%Y-%m-%dT%H:%M")
        bbook.set_state(chat_id, {"service": sid, "slot": iso, "step": bbook.STEP_NAME})
        await bot.send_message(chat_id,
                               f"Записываю на {dt:%d.%m в %H:%M}. Как вас зовут?",
                               business_connection_id=conn)
        await cb.answer()

    @dp.callback_query(F.data == "bok")
    async def bok(cb: CallbackQuery) -> None:
        chat_id = cb.message.chat.id
        state = bbook.get_state(chat_id)
        conn = bbook.conn_for(chat_id)
        if not state.get("slot"):
            await cb.answer("Заявка уже неактуальна")
            return
        sid = state["service"]
        dt = datetime.strptime(state["slot"], "%Y-%m-%dT%H:%M")
        svc = dik.find_service(sid) or {}
        if not dik.is_available(sid, dt):
            await bot.send_message(chat_id,
                                   "Увы, это время только что заняли. Выберите другое:",
                                   business_connection_id=conn,
                                   reply_markup=bbook.kb_days(sid))
            bbook.clear_state(chat_id)
            await cb.answer()
            return
        appt_id = db.add_appointment(
            cb.from_user.id, cb.from_user.username or "",
            state.get("name", ""), state.get("phone", ""),
            {"id": sid, "title": svc.get("title", ""), "dur": svc.get("time", 60),
             "price": int(svc.get("cost", 0))}, dt)
        row = db.get_appointment(appt_id)
        await notify_master(bot, row)
        await bot.send_message(chat_id,
                               f"Заявка отправлена на {dt:%d.%m в %H:%M}. "
                               f"{config.MASTER_NAME} подтвердит.",
                               business_connection_id=conn)
        bbook.clear_state(chat_id)
        await cb.answer("Отправлено")

    @dp.callback_query(F.data == "bcancel")
    async def bcancel(cb: CallbackQuery) -> None:
        conn = bbook.conn_for(cb.message.chat.id)
        bbook.clear_state(cb.message.chat.id)
        await bot.send_message(cb.message.chat.id, "Хорошо, отменил.",
                               business_connection_id=conn)
        await cb.answer()

    # ---------------- Telegram Business: бот смотрит личку мастера ----------------

    @dp.business_connection()
    async def on_business_connection(conn) -> None:
        try:
            business.save_connection(conn.id, conn.user.id)
            await bot.send_message(
                conn.user.id,
                "Готово! Теперь я вижу входящие сообщения и отвечаю, "
                f"если вы молчите дольше {silence_min()} минут.\n"
                "Если ответили сами — не вмешиваюсь.\n\n"
                "Настроить: /settings")
        except Exception:
            log.exception("бизнес-подключение не сохранилось")

    @dp.business_message()
    async def on_business_message(message: Message) -> None:
        try:
            if message.sender_business_bot is not None:
                return
            conn_id = message.business_connection_id or ""
            master = business.load_connection()[1]
            if not master and conn_id:
                try:
                    conn = await bot.get_business_connection(conn_id)
                    master = conn.user.id
                    business.save_connection(conn_id, master)
                except Exception:
                    log.exception("не удалось узнать владельца связи")
            role = "out" if message.from_user.id == master else "in"
            text = message.text or message.caption or "[медиа]"

            # отладка: что реально пришло (убрать после проверки)
            log.info("DEBUG biz: chat=%s text=%r caption=%r content_type=%s",
                     message.chat.id, message.text, message.caption,
                     message.content_type)

            # запоминаем имя собесодника клиента, чтобы /chats был читаемым
            if role == "in":
                frm = message.from_user
                full = " ".join(x for x in [frm.first_name, frm.last_name] if x).strip()
                db.remember_person(message.chat.id, full, frm.username or "")

            business.log_message(conn_id, message.chat.id, role, text)
            log.info("бизнес %s чат=%s: %s", role, message.chat.id, text[:60])

            if role != "in" or message.sender_business_bot is not None:
                return

            # клиент в процессе записи — продолжаем мини-диалог
            state = bbook.get_state(message.chat.id)
            step = state.get("step")

            # называет день словами — сразу показываем время
            if step == "day":
                day = bbook.match_day(text, state["service"])
                if day:
                    business.mark_answered(message.chat.id)
                    times = dik.free_times(state["service"], day)
                    if times:
                        await bot.send_message(
                            message.chat.id,
                            f"{day.day:02d}.{day.month:02d}. Свободное время:",
                            business_connection_id=conn_id,
                            reply_markup=bbook.kb_times(state["service"], times))
                        return
                    await bot.send_message(message.chat.id,
                                           "На этот день всё занято. Выберите другой:",
                                           business_connection_id=conn_id,
                                           reply_markup=bbook.kb_days(state["service"]))
                    return

            # называет время — переходим к имени
            if step == "time":
                day_slots = []
                for d in dik.free_days(state["service"])[:14]:
                    day_slots.extend(dik.free_times(state["service"], d))
                dt = bbook.match_time(text, day_slots)
                if dt:
                    business.mark_answered(message.chat.id)
                    state["slot"] = dt.strftime("%Y-%m-%dT%H:%M")
                    state["step"] = bbook.STEP_NAME
                    bbook.set_state(message.chat.id, state)
                    await bot.send_message(
                        message.chat.id,
                        f"Записываю на {dt:%d.%m в %H:%M}. Как вас зовут?",
                        business_connection_id=conn_id)
                    return
            if step == bbook.STEP_NAME:
                name = (text or "").strip()
                if 2 <= len(name) <= 40:
                    state["name"] = name
                    state["step"] = bbook.STEP_PHONE
                    bbook.set_state(message.chat.id, state)
                    business.mark_answered(message.chat.id)
                    await bot.send_message(message.chat.id,
                                           f"Приятно познакомиться, {name}! Оставьте номер телефона.",
                                           business_connection_id=conn_id)
                    return
                await bot.send_message(message.chat.id, "Напишите имя, пожалуйста.",
                                       business_connection_id=conn_id)
                return

            if step == bbook.STEP_PHONE:
                phone = norm_phone(text)
                if not phone:
                    await bot.send_message(message.chat.id,
                                           "Не разобрал номер. Например: +375 29 123 45 67",
                                           business_connection_id=conn_id)
                    return
                state["phone"] = phone
                state["step"] = bbook.STEP_CONFIRM
                bbook.set_state(message.chat.id, state)
                business.mark_answered(message.chat.id)
                dt = datetime.strptime(state["slot"], "%Y-%m-%dT%H:%M")
                svc = dik.find_service(state["service"]) or {}
                await bot.send_message(
                    message.chat.id,
                    f"Проверьте:\n<b>{svc.get('title','')}</b>\n"
                    f"📅 {dt:%d.%m в %H:%M}\n💰 {svc.get('cost',0):.0f} BYN\n"
                    f"👤 {state.get('name')}, {phone}\n📍 {config.ADDRESS}\n\nВсё верно?",
                    business_connection_id=conn_id, reply_markup=bbook.kb_confirm())
                return

            # клиент просит записаться — НЕ отвечаем сразу: запоминаем намерение,
            # кнопки уйдут через настроенную паузу в business.worker
            if bbook.has_intent(text, in_dialog=(step in ("day", "time"))):
                bbook.set_intent(message.chat.id, text)
                return
        except Exception:
            log.exception("ошибка обработки бизнес-сообщения")

    asyncio.create_task(reminder_loop(bot))
    asyncio.create_task(schedule_loop(bot))
    business.mark_backlog_done()  # не отвечаем на старое после перезапуска
    asyncio.create_task(business.worker(bot))
    log.info("бот запущен")
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
