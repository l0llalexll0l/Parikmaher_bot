"""SQLite-хранилище заявок и записей.

Пока это журнал бота. Когда подключим Dikidi — сюда будет стекаться его журнал,
а бот перестанет быть единственным источником правды.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

DB_PATH = Path(__file__).with_name("maria.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS appointments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER,
    username    TEXT,
    name        TEXT NOT NULL,
    phone       TEXT NOT NULL,
    service_id  TEXT NOT NULL,
    start_ts    TEXT NOT NULL,          -- ISO 'YYYY-MM-DDTHH:MM'
    dur_min     INTEGER NOT NULL,
    price       INTEGER NOT NULL,
    status      TEXT NOT NULL DEFAULT 'new',  -- new | confirmed | cancelled | done
    source      TEXT NOT NULL DEFAULT 'bot',
    notified_24 INTEGER NOT NULL DEFAULT 0,
    notified_2  INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_start ON appointments(start_ts);
"""


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)


def init_biz() -> None:
    """Таблицы для бизнес-переписок и настроек мастера."""
    with connect() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS biz (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            conn_id   TEXT,
            chat_id   INTEGER NOT NULL,
            role      TEXT NOT NULL,
            text      TEXT,
            ts        REAL NOT NULL,
            handled   INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_biz_chat ON biz(chat_id, ts);

        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value TEXT
        );

        CREATE TABLE IF NOT EXISTS people (
            chat_id  INTEGER PRIMARY KEY,
            name     TEXT,
            username TEXT,
            ts       REAL NOT NULL
        );
        """)


def get_setting(key: str, default: str = "") -> str:
    init_biz()
    with connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def remember_person(chat_id: int, name: str = "", username: str = "") -> None:
    """Запоминает имя собеседника, чтобы в /chats были имена, а не цифры."""
    if not chat_id:
        return
    import time as _t
    init_biz()
    with connect() as conn:
        row = conn.execute("SELECT name, username FROM people WHERE chat_id = ?",
                           (chat_id,)).fetchone()
        old_name = row["name"] if row else ""
        old_user = row["username"] if row else ""
        conn.execute(
            """INSERT INTO people (chat_id, name, username, ts) VALUES (?,?,?,?)
               ON CONFLICT(chat_id) DO UPDATE SET
                 name = excluded.name, username = excluded.username, ts = excluded.ts""",
            (chat_id, name or old_name, username or old_user, _t.time()))


def person(chat_id: int) -> dict:
    init_biz()
    with connect() as conn:
        row = conn.execute("SELECT name, username FROM people WHERE chat_id = ?",
                           (chat_id,)).fetchone()
    return {"name": row["name"] or "" if row else "",
            "username": row["username"] or "" if row else ""}


def set_setting(key: str, value: str) -> None:
    init_biz()
    with connect() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)))


def add_appointment(user_id: int, username: str, name: str, phone: str,
                    service: dict, start: datetime) -> int:
    with connect() as conn:
        cur = conn.execute(
            """INSERT INTO appointments
               (user_id, username, name, phone, service_id, start_ts, dur_min, price, status, source, created_at)
               VALUES (?,?,?,?,?,?,?,?, 'new', 'bot', ?)""",
            (user_id, username, name, phone, service["id"],
             start.strftime("%Y-%m-%dT%H:%M"), service["dur"], service["price"],
             datetime.now().strftime("%Y-%m-%dT%H:%M:%S")),
        )
        return int(cur.lastrowid)


def busy_intervals(day: datetime, exclude_id: int | None = None) -> list[tuple[datetime, datetime]]:
    """Занятые интервалы за день — из наших записей."""
    day_start = day.strftime("%Y-%m-%dT00:00")
    day_end = day.strftime("%Y-%m-%dT23:59")
    sql = ("SELECT start_ts, dur_min FROM appointments "
           "WHERE status != 'cancelled' AND start_ts >= ? AND start_ts <= ?")
    params: list = [day_start, day_end]
    if exclude_id is not None:
        sql += " AND id != ?"
        params.append(exclude_id)
    with connect() as conn:
        rows = conn.execute(sql + " ORDER BY start_ts", params).fetchall()
    out = []
    for r in rows:
        start = datetime.strptime(r["start_ts"], "%Y-%m-%dT%H:%M")
        out.append((start, start + timedelta(minutes=r["dur_min"])))
    return out


def get_appointment(appt_id: int):
    with connect() as conn:
        return conn.execute("SELECT * FROM appointments WHERE id = ?", (appt_id,)).fetchone()


def cancel_appointment(appt_id: int) -> bool:
    with connect() as conn:
        cur = conn.execute(
            "UPDATE appointments SET status='cancelled' WHERE id=? AND status!='cancelled'",
            (appt_id,))
        return cur.rowcount > 0


def agenda(days: int = 3) -> list[sqlite3.Row]:
    now = datetime.now().strftime("%Y-%m-%dT%H:%M")
    until = (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%dT23:59")
    with connect() as conn:
        return conn.execute(
            """SELECT * FROM appointments
               WHERE status != 'cancelled' AND start_ts >= ? AND start_ts <= ?
               ORDER BY start_ts""",
            (now, until),
        ).fetchall()


def stats() -> dict:
    with connect() as conn:
        total = conn.execute("SELECT COUNT(*) c FROM appointments").fetchone()["c"]
        cancelled = conn.execute(
            "SELECT COUNT(*) c FROM appointments WHERE status='cancelled'").fetchone()["c"]
    return {"total": total, "cancelled": cancelled, "alive": total - cancelled}


def due_reminders(kind: str, minutes_before: int, window_min: int = 10) -> list[sqlite3.Row]:
    """Записи, которым пора напомнить: старт через minutes_before +/- window_min."""
    col = "notified_24" if kind == "24" else "notified_2"
    lo = (datetime.now() + timedelta(minutes=minutes_before - window_min)) \
        .strftime("%Y-%m-%dT%H:%M")
    hi = (datetime.now() + timedelta(minutes=minutes_before + window_min)) \
        .strftime("%Y-%m-%dT%H:%M")
    with connect() as conn:
        return conn.execute(
            f"""SELECT * FROM appointments
                WHERE status != 'cancelled' AND {col} = 0
                  AND start_ts >= ? AND start_ts <= ?""",
            (lo, hi),
        ).fetchall()


def mark_reminded(appt_id: int, kind: str) -> None:
    col = "notified_24" if kind == "24" else "notified_2"
    with connect() as conn:
        conn.execute(f"UPDATE appointments SET {col} = 1 WHERE id = ?", (appt_id,))
