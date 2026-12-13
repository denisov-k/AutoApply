"""Входы на сайты в браузере сервера (browser/site_login.mjs): статус, вход, cookies через бота.

getmatch: бот входит сам по коду из письма. Хабр Карьера: вход только вручную (капча), поэтому владелец входит в
своём Chrome, выгружает cookies сайта расширением (например, «Get cookies.txt LOCALLY») и присылает файл боту.
Бот удаляет сообщение с файлом, импортирует cookies в профиль браузера сервера и удаляет файл.
Статус проверки хранится в kv site_login:<сайт> (обновляет и отправка форм, aa/apply/webforms.py).
"""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time

import httpx

from aa.core import WORK_DIR, db, kv_get, kv_set
from aa.i18n import N_, tr

SITES = {"habr": N_("Хабр Карьера"), "getmatch": N_("getmatch")}
COOKIE_HOWTO = N_("🍪 <b>Вход в {p0}</b>: сайт показывает капчу при входе, поэтому войдите в своём Chrome, затем выгрузите "
                  "cookies этого сайта расширением (например, «Get cookies.txt LOCALLY» → Export) и пришлите файл сюда. "
                  "Бот удалит сообщение, перенесёт вход в браузер сервера и удалит файл. В файле ваш вход на сайт: "
                  "никому больше его не отправляйте. Отменить: /setup")


def record(site: str, ok: bool) -> None:
    kv_set(db(), f"site_login:{site}", json.dumps({"ok": ok, "at": time.time()}))


def status(site: str) -> dict | None:
    try:
        return json.loads(kv_get(db(), f"site_login:{site}", "") or "null")
    except ValueError:
        return None


def check_all(notify: bool = True) -> None:
    """Проверить входы на все сайты (запускает браузер, до минуты на сайт)."""
    from aa import bot
    from aa.apply import webforms
    if webforms.busy():
        if notify:
            bot.send(tr("Браузер сервера сейчас занят формами, проверю входы позже: /accounts"))
        return
    for site in SITES:
        webforms.site_login("check", site)
    if notify:
        from aa.bot.setup_wizard import accounts
        bot.send(*accounts())


def login_getmatch() -> None:
    from aa import bot
    from aa.apply import webforms
    ok = webforms.site_login("login", "getmatch")
    bot.send(tr("✅ Вход в getmatch выполнен.") if ok else
             tr("❌ Войти в getmatch не получилось: код из письма не пришёл или сайт не принял. Попробуйте позже."))


def ask_cookies(site: str) -> None:
    from aa import bot
    kv_set(db(), "await_edit", f"w:cookies_{site}")
    bot.send(tr(COOKIE_HOWTO, p0=tr(SITES[site])))


def on_cookies(m: dict, site: str) -> None:
    """Файл cookies от владельца: в профиль браузера сервера, файл удалить."""
    from aa import bot
    from aa.apply import webforms
    try:
        bot.api("deleteMessage", chat_id=m["chat"]["id"], message_id=m["message_id"])
    except Exception:  # noqa: BLE001
        bot.send(tr("Не смог удалить сообщение с cookies, удалите его сами."))
    doc = m.get("document") or {}
    if (doc.get("file_size") or 0) > 2 * 1024 * 1024:
        bot.send(tr("Файл слишком большой для cookies. Выгрузите cookies только этого сайта."))
        return
    info = bot.api("getFile", file_id=doc["file_id"])
    ext = ".json" if re.search(r"\.json$", doc.get("file_name") or "", re.I) else ".txt"
    dst = WORK_DIR / f"cookies_{secrets.token_hex(8)}{ext}"

    def job():
        try:
            r = httpx.get(f"https://api.telegram.org/file/bot{os.environ['TG_BOT_TOKEN']}/{info['file_path']}", timeout=60)
            r.raise_for_status()
            dst.write_bytes(r.content)
            webforms.site_login("import", str(dst))
        finally:
            dst.unlink(missing_ok=True)
        ok = webforms.site_login("check", site)
        bot.send(tr("✅ Вход в {p0} перенесён, файл удалён.", p0=tr(SITES[site])) if ok else
                 tr("❌ Вход в {p0} не появился. Проверьте, что выгружали cookies, будучи вошедшим, и пришлите файл ещё раз: /accounts",
                    p0=tr(SITES[site])))
    threading.Thread(target=job, daemon=True).start()
