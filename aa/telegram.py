"""Отправка в Telegram: сообщения и фото владельцу, разовые предупреждения, вызов Bot API, экранирование HTML.

Нижний уровень: импортирует только core. Интерфейс бота (команды, кнопки, очередь) — пакет aa/bot/."""
from __future__ import annotations

import html
import logging
import os
import time

import httpx

from aa.core import db, kv_get, kv_set, redact
log = logging.getLogger("aa.telegram")


def api(method: str, **params):
    token = os.environ["TG_BOT_TOKEN"]
    r = httpx.post(f"https://api.telegram.org/bot{token}/{method}", json=params, timeout=70)
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"telegram {method}: {data}")
    return data["result"]


def chat_id() -> str | None:
    return os.environ.get("TG_CHAT_ID") or None


def send(text: str, buttons: list[list[tuple[str, str]]] | None = None) -> int | None:
    cid = chat_id()
    if not cid:
        log.warning("TG_CHAT_ID не задан — напишите боту /start")
        return None
    params = {"chat_id": cid, "text": redact(text)[:4096], "parse_mode": "HTML", "disable_web_page_preview": True}
    if buttons:   # тексты и подписи уже на языке пользователя: tr() при сборке сообщения (aa/i18n.py)
        params["reply_markup"] = markup(buttons)
    try:
        return api("sendMessage", **params)["message_id"]
    except Exception as e:  # noqa: BLE001
        log.error("send: %s", e)
        return None


def markup(buttons: list[list[tuple[str, str]]]) -> dict:
    """Кнопки: (текст, данные); данные-ссылка (https://…) — кнопка-ссылка, остальное — callback."""
    return {"inline_keyboard": [[{"text": t, "url": d} if d.startswith(("https://", "http://")) else
                                 {"text": t, "callback_data": d} for t, d in row] for row in buttons]}


def alert_once(key: str, text: str, hours: float = 6) -> None:
    """Громкое предупреждение владельцу, не чаще раза в `hours` часов на один key."""
    con = db()
    if time.time() - float(kv_get(con, f"alert:{key}", "0") or 0) < hours * 3600:
        return
    if send(text) is not None:
        kv_set(con, f"alert:{key}", str(time.time()))


def alert_clear(key: str) -> None:
    """Проблема ушла: следующее появление снова предупредит сразу."""
    con = db()
    if kv_get(con, f"alert:{key}", ""):
        kv_set(con, f"alert:{key}", "")


def send_photo(data: bytes, caption: str = "", html_caption: bool = False) -> int | None:
    token, cid = os.environ["TG_BOT_TOKEN"], chat_id()
    if not cid:
        return None
    params = {"chat_id": cid, "caption": redact(caption)[:1000]}
    if html_caption:
        params["parse_mode"] = "HTML"
    try:
        r = httpx.post(f"https://api.telegram.org/bot{token}/sendPhoto", data=params,
                       files={"photo": ("image.png", data)}, timeout=60)
        return r.json().get("result", {}).get("message_id")
    except Exception as e:  # noqa: BLE001
        log.error("send_photo: %s", e)
        return None


def esc(s) -> str:
    return html.escape(str(s or ""))


# ---------------------------------------------------------------- ожидание ответа владельца текстом

def expect(con, what: str) -> None:
    """Бот ждёт от владельца текст: «вид:ключ» (вид — обработчик в aa/bot/awaits.py и т.п., ключ — к чему ответ)."""
    kv_set(con, "await_edit", what)


def expected(con) -> str:
    """Чего бот ждёт от владельца («вид:ключ»), "" — ничего."""
    return kv_get(con, "await_edit", "") or ""


def clear_expected(con) -> None:
    kv_set(con, "await_edit", "")
