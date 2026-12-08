"""Полная очистка перед передачей бота заказчице.

Удаляет ВСЁ, что накопилось при тестах:
  - переписки (biz)
  - имена собеседников (people)
  - заявки (appointments)
  - состояния мини-диалога записи
  - режимы чатов (guard)

НЕ трогает: подключение Telegram Business (business.txt), master.txt, настройки
по умолчанию (enabled=1) — их ставит заново.
"""
import sqlite3

import db

db.init_db()
db.init_biz()

c = sqlite3.connect("maria.db")
c.row_factory = sqlite3.Row

before = {
    "appointments": c.execute("SELECT COUNT(*) FROM appointments").fetchone()[0],
    "biz": c.execute("SELECT COUNT(*) FROM biz").fetchone()[0],
    "people": c.execute("SELECT COUNT(*) FROM people").fetchone()[0],
    "settings": c.execute("SELECT COUNT(*) FROM settings").fetchone()[0],
}

c.execute("DELETE FROM appointments")
c.execute("DELETE FROM biz")
c.execute("DELETE FROM people")
c.execute("DELETE FROM settings")
c.execute("DELETE FROM sqlite_sequence WHERE name IN ('appointments','biz')")
c.commit()
c.execute("VACUUM")
c.close()

# только рабочие настройки по умолчанию
db.set_setting("enabled", "1")
db.set_setting("silence_min", "5")

after_conn = db.connect()
counts = {t: after_conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
          for t in ("appointments", "biz", "people", "settings")}
after_conn.close()

print("БЫЛО: ", before)
print("СТАЛО:", counts)
print()
print("Настройки:", {r["key"]: r["value"] for r in
                     db.connect().execute("SELECT key, value FROM settings")})
print("business.txt:", open("business.txt", encoding="utf-8").read().replace("\n", " | "))
print("master.txt:", open("master.txt", encoding="utf-8").read().strip())
