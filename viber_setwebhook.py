"""Выставить вебхук Viber на публичный адрес.

Использование:
    python viber_setwebhook.py https://<адрес>/viber

Адрес должен быть HTTPS с валидным сертификатом.
После выставления Viber прислает событие webhook — в логе будет «вебхук проверен».
"""
import sys

import requests

from viber import TOKEN


def main() -> None:
    if not TOKEN:
        raise SystemExit("VIBER_TOKEN не задан в .env")
    if len(sys.argv) < 2:
        raise SystemExit("Укажи адрес: python viber_setwebhook.py https://xxx/viber")

    url = sys.argv[1]
    r = requests.post("https://chatapi.viber.com/pa/set_webhook",
                      headers={"X-Viber-Auth-Token": TOKEN},
                      json={"url": url, "event_types": ["message", "subscribed",
                                                        "conversation_started"]},
                      timeout=25)
    print("ответ Viber:", r.status_code)
    print(r.text[:400])


if __name__ == "__main__":
    main()
