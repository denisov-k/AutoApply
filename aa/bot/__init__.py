"""Telegram-бот: отчёты, очередь на подтверждение, кнопки, правка текста, команды /run /stats."""
from __future__ import annotations

import html
import logging
import os
import time

import httpx

from aa.core import db, kv_get, kv_set

log = logging.getLogger("aa.bot")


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
    params = {"chat_id": cid, "text": text[:4096], "parse_mode": "HTML", "disable_web_page_preview": True}
    if buttons:   # тексты и подписи уже на языке пользователя: tr() при сборке сообщения (aa/i18n.py)
        params["reply_markup"] = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]}
    try:
        return api("sendMessage", **params)["message_id"]
    except Exception as e:  # noqa: BLE001
        log.error("send: %s", e)
        return None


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
    params = {"chat_id": cid, "caption": caption[:1000]}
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


# Очередь и команды: модули пакета. Импорт в конце: им нужен транспорт выше (bot.send и т.д.).
from aa.bot.queue import chat_card, form_view, forms_howto, menu_view, send_menu, vacancy_card  # noqa: E402
from aa.bot.commands import (COMMANDS, handle_callback, handle_text, live_text, main_view,  # noqa: E402
                             process_updates, run_in_progress, serve_forever, set_commands, start_claude, stats_view)

__all__ = ["api", "chat_id", "send", "send_photo", "alert_once", "alert_clear", "esc",
           "chat_card", "form_view", "forms_howto", "menu_view", "send_menu", "vacancy_card",
           "COMMANDS", "handle_callback", "handle_text", "live_text", "main_view", "process_updates",
           "run_in_progress", "serve_forever", "set_commands", "start_claude", "stats_view"]
