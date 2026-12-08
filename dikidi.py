"""Заготовка синхронизации с DIKIDI.

Сейчас НЕ используется — бот ведёт свой журнал. Когда Мария даст доступ,
включаем чтение её записей, чтобы бот видел занятые окна и её реальные записи.

Как это работает (проверено по открытому врапперу ixtora/dikidi-api):
  1) POST https://auth.dikidi.ru/ajax/user/auth/
        number=<телефон>, password=<пароль>   -> сессионные cookie
  2) GET  https://beauty.dikidi.ru/owner/ajax/journal/appointment_list/
        ?company=<id>&start=YYYY-MM-DD&end=YYYY-MM-DD&limit=50
        -> список записей: время, услуга, имя и телефон клиента

Это внутренний AJAX кабинета, а не публичный API.
Риски: может измениться после обновления Dikidi; формально может нарушать
пользовательское соглашение. Для пилота — приемлемо, для продажи — просить
официальную интеграцию в DIKIDI Business (Настройки -> Интеграция).
"""
from __future__ import annotations

import os
from datetime import datetime

import requests

AUTH_URL = "https://auth.dikidi.net/ajax/user/auth/"
JOURNAL_URL = "https://dikidi.net/ru/owner/ajax/journal/appointment_list/"

LOGIN = os.environ.get("DIKIDI_LOGIN", "").strip()
PASSWORD = os.environ.get("DIKIDI_PASSWORD", "").strip()
COMPANY_ID = os.environ.get("DIKIDI_COMPANY", "2084744").strip()

HEADERS = {"user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
           "x-requested-with": "XMLHttpRequest"}

# Проверено 06.12.2026:
#   auth.dikidi.net -> {"callback":["sw.auth.complete('...')"],"auth_metrics":{"user_id":...}}
#   журнал          -> {"error":0,"appointments":[...],"count":N}
# Услуги/график (/ru/owner/ajax/services/filter/, /schedules/page/) на тарифе
# «Базовый» отвечают «Недостаточно прав» — нужен тариф повыше.


class Dikidi:
    def __init__(self) -> None:
        self.session = requests.Session()

    def login(self) -> bool:
        if not LOGIN or not PASSWORD:
            return False
        r = self.session.post(AUTH_URL, data={"number": LOGIN, "password": PASSWORD},
                              headers=HEADERS, timeout=20)
        data = r.json()
        return "callback" in data and "sw.auth.complete" in str(data.get("callback"))

    def appointments(self, start: datetime, end: datetime, limit: int = 100) -> list[dict]:
        """Записи за период. Пусто, если доступа нет."""
        r = self.session.get(JOURNAL_URL, params={
            "company": COMPANY_ID, "client": "",
            "start": start.strftime("%Y-%m-%d"), "end": end.strftime("%Y-%m-%d"),
            "date_field": "", "date_order": "", "sort_field": "", "sort_order": "",
            "limit": limit, "offset": 0, "first": 1,
        }, headers=HEADERS, timeout=20)
        data = r.json()
        return data.get("appointments", []) or []


def is_configured() -> bool:
    return bool(LOGIN and PASSWORD)
