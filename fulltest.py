"""Полная проверка всех функций бота без Telegram.

Покрывает: настройки, рабочие часы, запись, распознавание, напоминания,
бизнес-режим, чистку ответов, безопасность.

Запуск: python fulltest.py
"""
from __future__ import annotations

import sys
from datetime import date, datetime, timedelta

import biz_booking as bb
import business as bz
import config
import db
import dikidi_public as dik
import bot as botmod

ok = fail = 0
fails: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global ok, fail
    if cond:
        ok += 1
        print(f"  OK   {name}" + (f" — {detail}" if detail else ""))
    else:
        fail += 1
        fails.append(name)
        print(f"  FAIL {name}" + (f" — {detail}" if detail else ""))


def section(title: str) -> None:
    print(f"\n=== {title} ===")


def main() -> None:
    db.init_db()
    db.init_biz()

    # ---------------- 1. Настройки
    section("1. Настройки: включение/выключение")
    db.set_setting("enabled", "1")
    check("по умолчанию включён", botmod.bot_enabled())
    db.set_setting("enabled", "0")
    check("выключается", not botmod.bot_enabled())
    db.set_setting("enabled", "1")
    check("включается обратно", botmod.bot_enabled())

    section("2. Задержка ответа")
    botmod.set_silence_min(7)
    check("ставится 7 мин", botmod.silence_min() == 7, str(botmod.silence_min()))
    botmod.set_silence_min(999)
    check("ограничение сверху 180", botmod.silence_min() == 180)
    botmod.set_silence_min(0)
    check("ограничение снизу 1", botmod.silence_min() == 1)
    botmod.set_silence_min(5)

    section("3. Рабочие часы")
    for raw, expect in [("09:00-21:00", (540, 1260)),
                        ("9-21", (540, 1260)),
                        ("22:00-06:00", (1320, 360)),
                        ("09-09", None),
                        ("25:00-30:00", None),
                        ("привет", None),
                        ("", None)]:
        check(f"разбор «{raw}»", botmod.parse_hours(raw) == expect, str(botmod.parse_hours(raw)))

    db.set_setting("work_hours", "09:00-21:00")
    check("часы сохраняются", botmod.work_hours() == "09:00-21:00")
    db.set_setting("work_hours", "")

    # ---------------- 2. Телефон
    section("4. Разбор телефона")
    for raw, want in [("8029 376 06 06", "+375293760606"),
                      ("+375 (29) 376-06-06", "+375293760606"),
                      ("293760606", "+375293760606"),
                      ("375293760606", "+375293760606"),
                      ("8-029-376-06-06", "+375293760606"),
                      ("12345", None),
                      ("", None),
                      ("абракадабра", None),
                      ("+7 999 123 45 67", "+79991234567")]:
        got = botmod.norm_phone(raw)
        check(f"«{raw}»", got == want, f"{got}")

    # ---------------- 3. Dikidi
    section("5. Данные из Dikidi")
    svc = dik.services()
    check("услуги загружены", len(svc) == 19, f"{len(svc)} шт.")

    color = [s for s in svc.values() if "окраш" in s["title"].lower()]
    cuts = [s for s in svc.values() if "стриж" in s["title"].lower()]
    check("окрашивания есть", len(color) > 0, f"{len(color)}")
    check("стрижки есть", len(cuts) > 0, f"{len(cuts)}")

    any_id = next(iter(svc))
    master = dik.master_for(any_id)
    check("мастер определён", bool(master), str(master.get("name") if master else None))

    days = dik.free_days(any_id)
    check("свободные дни есть", len(days) > 0, str(days[:2]))

    slot = None
    for d in days:
        t = dik.free_times(any_id, d)
        if t:
            slot = t[0]
            break
    check("свободный слот есть", slot is not None, str(slot))

    # ---------------- 4. Распознавание
    section("6. Намерение записаться")
    for text, expect in [("хочу записаться", True),
                         ("Когда есть окна?", True),
                         ("окошко свободно?", True),
                         ("Можно к вам в субботу?", True),
                         ("привет", False),
                         ("сколько стоит", False),
                         ("спасибо", False)]:
        check(f"«{text}»", bb.has_intent(text) == expect)

    check("в диалоге ловит день", bb.has_intent("четверг", in_dialog=True))
    check("вне диалога не ловит день", not bb.has_intent("четверг", in_dialog=False))

    section("7. Подбор услуги по контексту")
    kb = bb.kb_services("окрашивание")
    names = [b.text.lower() for row in kb.inline_keyboard for b in row]
    check("окрашивание фильтруется", all("краш" in n or "тонир" in n for n in names),
          f"{len(names)} кнопок")

    kb2 = bb.kb_services("стрижка")
    names2 = [b.text.lower() for row in kb2.inline_keyboard for b in row]
    check("стрижка фильтруется", all("стриж" in n for n in names2), f"{len(names2)} кнопок")

    kb3 = bb.kb_services("абракадабра")
    check("без контекста — весь прайс", len(kb3.inline_keyboard) > 0)

    section("8. Разбор дня словами")
    today = date.today()
    wd_names = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
    for d in days[:3]:
        word = wd_names[d.weekday()]
        got = bb.match_day(word, any_id)
        # бот берёт первый свободный день с таким днём недели
        same_wd = [x for x in days if x.weekday() == d.weekday() and x > today]
        expect = same_wd[0] if same_wd else None
        check(f"«{word}» → {expect}", got == expect, str(got))

    got = bb.match_day("29.12", any_id)
    check("«29.12»", got == date(2026, 12, 29) or got is None, str(got))
    check("«абракадабра» → None", bb.match_day("абракадабра", any_id) is None)

    section("9. Разбор времени")
    all_slots = []
    for d in days[:14]:
        all_slots.extend(dik.free_times(any_id, d))
    if all_slots and slot:
        got = bb.match_time(f"{slot.hour}:{slot.minute:02d}", all_slots)
        check(f"«{slot.hour}:{slot.minute:02d}»", got == slot, str(got))
    check("«абракадабра» → None", bb.match_time("абракадабра", all_slots) is None)

    # ---------------- 5. Запись
    section("10. Полный цикл записи")
    booking_sid = next(iter(color), any_id) if color else any_id
    booking_sid = booking_sid["id"] if isinstance(booking_sid, dict) else booking_sid
    bdays = dik.free_days(booking_sid)
    bslot = None
    for d in bdays:
        t = dik.free_times(booking_sid, d)
        if t:
            bslot = t[0]
            break

    if bslot:
        check("слот свободен до записи", dik.is_available(booking_sid, bslot))
        service = dik.find_service(booking_sid)
        appt = db.add_appointment(
            777001, "fulltest", "Тест Полный", "+375291234567",
            {"id": booking_sid, "title": service["title"],
             "dur": service["time"], "price": int(service["cost"])}, bslot)
        row = db.get_appointment(appt)
        check("заявка создана", row is not None, f"id={appt}")
        check("двойная бронь невозможна", not dik.is_available(booking_sid, bslot))
        db.cancel_appointment(appt)
        check("после отмены слот свобоен", dik.is_available(booking_sid, bslot))
        with db.connect() as c:
            c.execute("DELETE FROM appointments WHERE id = ?", (appt,))
    else:
        check("слот для записи", False, "нет свободных слотов")

    section("11. Состояние мини-диалога")
    bb.set_state(888002, {"step": "name", "service": any_id})
    st = bb.get_state(888002)
    check("состояние сохраняется", st.get("step") == "name")
    bb.clear_state(888002)
    check("состояние очищается", bb.get_state(888002) == {})

    # ---------------- 6. Бизнес-режим
    section("12. Чистка ответов (без повторных приветствий)")
    check("в диалоге приветствие срезано",
          bz.clean_reply("Здравствуйте! Стрижка 60 BYN.", True) == "Стрижка 60 BYN.")
    check("в первом сообщении приветствие остаётся",
          bz.clean_reply("Здравствуйте! Стрижка 60 BYN.", False).startswith("Здравствуйте"))
    check("кавычки обрезаются",
          bz.clean_reply('"Стрижка 60 BYN"', False) == "Стрижка 60 BYN")

    section("13. Пропуск лишних сообщений")
    for text, expect in [("спасибо", True), ("ок", True), ("[медиа]", True),
                         ("хочу записаться", False), ("сколько стоит?", False)]:
        check(f"skip «{text}»", bz.should_skip(text) == expect)

    section("14. Очередь бизнес-сообщений")
    db.init_biz()
    with db.connect() as c:
        c.execute("DELETE FROM biz WHERE chat_id = 999003")
    import time
    now = time.time()
    with db.connect() as c:
        c.execute("INSERT INTO biz (conn_id, chat_id, role, text, ts, handled) VALUES (?,?,?,?,?,0)",
                  ("test", 999003, "in", "хочу записаться", now - 400))
    pending = bz.pending_chats(300)
    found = any(r["chat_id"] == 999003 for r in pending)
    check("старое сообщение в очереди", found)
    check("текст вопроса собран",
          any("записаться" in r["text"] for r in pending if r["chat_id"] == 999003))

    bz.mark_answered(999003)
    pending2 = bz.pending_chats(300)
    check("после ответа из очереди уходит",
          not any(r["chat_id"] == 999003 for r in pending2))

    with db.connect() as c:
        c.execute("DELETE FROM biz WHERE chat_id = 999003")

    section("15. Медиа не съедает вопрос")
    with db.connect() as c:
        c.execute("DELETE FROM biz WHERE chat_id = 999004")
        c.execute("INSERT INTO biz (conn_id, chat_id, role, text, ts, handled) VALUES (?,?,?,?,?,0)",
                  ("test", 999004, "in", "хочу записаться на стрижку", now - 400))
        c.execute("INSERT INTO biz (conn_id, chat_id, role, text, ts, handled) VALUES (?,?,?,?,?,0)",
                  ("test", 999004, "in", "[медиа]", now - 300))
    p = [r for r in bz.pending_chats(300) if r["chat_id"] == 999004]
    check("вопрос найден при последнем медиа", len(p) == 1)
    check("в тексте есть вопрос, нет медиа",
          p and "медиа" not in p[0]["text"] and "стрижку" in p[0]["text"])
    with db.connect() as c:
        c.execute("DELETE FROM biz WHERE chat_id = 999004")

    section("16. Лимит ответов в сутки")
    with db.connect() as c:
        c.execute("DELETE FROM biz WHERE chat_id = 999005")
        for _ in range(3):
            c.execute("INSERT INTO biz (conn_id, chat_id, role, text, ts) VALUES (?,?,?,?,?)",
                      ("test", 999005, "bot", "ответ", now - 100))
    check("считает ответы", bz.bot_answers_today(999005) == 3, str(bz.bot_answers_today(999005)))
    with db.connect() as c:
        c.execute("DELETE FROM biz WHERE chat_id = 999005")

    # ---------------- 7. Напоминания
    section("17. Напоминания")
    db.set_setting("enabled", "1")
    with db.connect() as c:
        c.execute("DELETE FROM appointments WHERE user_id = 777003")
    soon = datetime.now() + timedelta(hours=24, minutes=2)
    sid_any = next(iter(dik.services()))
    appt2 = db.add_appointment(
        777003, "reminder", "Тест Напом", "+375291111111",
        {"id": sid_any, "title": "услуга", "dur": 60, "price": 50},
        soon.replace(second=0, microsecond=0))
    due24 = db.due_reminders("24", 24 * 60, window_min=20)
    check("напоминание за 24ч найдено", any(r["id"] == appt2 for r in due24))
    db.mark_reminded(appt2, "24")
    due24b = db.due_reminders("24", 24 * 60, window_min=20)
    check("после отметки не повторяется", not any(r["id"] == appt2 for r in due24b))
    with db.connect() as c:
        c.execute("DELETE FROM appointments WHERE id = ?", (appt2,))

    # ---------------- 8. Клавиатуры
    section("18. Клавиатуры собираются")
    try:
        kb = botmod.kb_settings()
        buttons = [b.text for row in kb.inline_keyboard for b in row]
        check("настройки: есть тумблер", any("Выключить" in b or "Включить" in b for b in buttons))
        check("настройки: есть задержка", any("Задержка" in b for b in buttons))
        check("настройки: есть рабочие часы", any("Рабочие часы" in b for b in buttons))
        check("настройки: есть статистика", any("Статистика" in b for b in buttons))
    except Exception as e:
        check("клавиатура настроек", False, str(e))

    try:
        kb = botmod.kb_master(123)
        texts = [b.text for row in kb.inline_keyboard for b in row]
        check("карточка: подтвердить", any("Записал" in t for t in texts))
        check("карточка: отклонить", any("Не получится" in t for t in texts))
        check("карточка: журнал", any("Журнал" in t for t in texts))
    except Exception as e:
        check("клавиатура мастера", False, str(e))

    # ---------------- 9. Безопасность
    section("19. Доступ к настройкам")
    master = int(botmod.master_id()) if botmod.master_id() else 0
    check("master_id задан", master > 0, str(master))
    check("чужой не мастер", not botmod.is_master(master + 1))
    check("сам мастер — мастер", botmod.is_master(master))

    # ---------------- 10. Статистика
    section("20. Статистика")
    s = db.stats()
    check("статистика считает", all(k in s for k in ("total", "cancelled", "alive")), str(s))

    print(f"\n{'=' * 50}")
    print(f"ИТОГО: {ok} ок, {fail} провалов")
    if fails:
        print("Провалы:")
        for f in fails:
            print("  -", f)
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    main()
