"""Viber-адаптер: принимает сообщения и отвечает тем же движком, что и Telegram.

Viber Bot API:
  вебхук  POST /viber с заголовком X-Viber-Auth-Token
  ответ   POST https://chatapi.viber.com/pa/send_message

Что нужно, чтобы заработало:
  1) создать бота на partners.viber.com -> получить токен
  2) запустить: python viber.py (порт VIBER_PORT, по умолчанию 8081)
  3) выставить вебхук на публичный адрес: python viber_setwebhook.py https://<домен>/viber
  4) публичный HTTPS. serveo.net годится для теста, но адрес живёт пока висит SSH —
     для постоянной работы нужен VPS с доменом.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

import requests
from aiohttp import web

import config
import business
import db

log = logging.getLogger("maria-bot.viber")

API = "https://chatapi.viber.com/pa"
PORT = int(os.environ.get("VIBER_PORT", "8081"))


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
TOKEN = os.environ.get("VIBER_TOKEN", "").strip()


def send(user_id: str, text: str) -> None:
    """Ответить клиенту в Viber."""
    if not TOKEN:
        log.warning("VIBER_TOKEN не задан")
        return
    try:
        requests.post(f"{API}/send_message",
                      headers={"X-Viber-Auth-Token": TOKEN},
                      json={"receiver": user_id, "min_api_version": 7,
                            "type": "text", "text": text[:4000]},
                      timeout=20)
    except Exception:
        log.exception("не смог отправить в Viber")


def remember(user_id: str, role: str, text: str) -> None:
    business.log_message("viber", int(user_id) if user_id.isdigit() else 0, role, text)


def reply(user_id: str, text: str) -> str:
    """Ответ понимающим движком; при сбое — заготовка."""
    history = []
    with db.connect() as c:
        rows = c.execute(
            "SELECT role, text FROM biz WHERE conn_id='viber' AND chat_id=? "
            "ORDER BY ts DESC LIMIT 8",
            (int(user_id) if user_id.isdigit() else 0,)).fetchall()
    for r in reversed(rows):
        history.append(("Клиент: " if r["role"] == "in" else "Мастер: ") + (r["text"] or ""))
    answer = business.ask_ollama(text, history) or business.fallback_reply(text)
    return answer


async def handle(request: web.Request) -> web.Response:
    if TOKEN and request.headers.get("X-Viber-Auth-Token") != TOKEN:
        return web.json_response({"status": 1}, status=403)

    data = await request.json()
    event = data.get("event")

    if event == "webhook":
        log.info("viber: вебхук проверен")
        return web.json_response({"status": 0})

    if event == "subscribed":
        user = data.get("user", {})
        send(user.get("id", ""), "Здравствуйте! Это бот записи. Напишите, на какую услугу хотите записаться.")
        return web.json_response({"status": 0})

    if event == "message":
        sender = data.get("sender", {})
        user_id = sender.get("id", "")
        text = (data.get("message", {}) or {}).get("text", "")
        if not user_id or not text:
            return web.json_response({"status": 0})

        if not (db.get_setting("enabled", "1") == "1"):
            send(user_id, "Сейчас запись через бота приостановлена. "
                          f"Записаться можно здесь: {config.DIKIDI_URL}")
            return web.json_response({"status": 0})

        remember(user_id, "in", text)
        answer = reply(user_id, text)
        remember(user_id, "bot", answer)
        send(user_id, answer)
        log.info("viber: ответил %s", user_id)

    return web.json_response({"status": 0})


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    db.init_db()
    db.init_biz()
    app = web.Application()
    app.router.add_post("/viber", handle)
    log.info("Viber слушает порт %s", PORT)
    web.run_app(app, host="0.0.0.0", port=PORT, print=None)


if __name__ == "__main__":
    main()
