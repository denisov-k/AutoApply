"""Сводка владельцу одним сообщением: задачи по профилям (формы, прогон поиска) копят строки здесь, последняя задача
набора (jobs: digest) отправляет их вместе. Так на час работы приходит одно сообщение, а не по одному на профиль.

Разделы: forms — исходы форм, которые изменились; sent — отправленные формы (скриншоты по кнопке); run — итоги
прогона по профилям (aa/report.combined).
"""
from __future__ import annotations

import json
import logging
import time

from aa.core import db, kv_get, kv_set

log = logging.getLogger("aa.digest")
KEY = "digest"
SHOTS_KEEP = 20   # сколько последних наборов скриншотов помнить для кнопки


def add(section: str, item, con=None) -> None:
    con = con or db()
    data = json.loads(kv_get(con, KEY, "") or "{}")
    data.setdefault(section, []).append(item)
    kv_set(con, KEY, json.dumps(data, ensure_ascii=False))


def take(con=None) -> dict:
    con = con or db()
    data = json.loads(kv_get(con, KEY, "") or "{}")
    kv_set(con, KEY, "")
    return data


def save_shots(paths: list[str], con=None) -> str:
    """Скриншоты отправленных форм для кнопки «📷»: ключ набора."""
    con = con or db()
    sid = str(int(time.time() * 1000))[-9:]
    kv_set(con, f"digest_shots:{sid}", json.dumps(paths))
    old = con.execute("SELECT k FROM kv WHERE k LIKE 'digest_shots:%' AND v!='' ORDER BY k DESC").fetchall()[SHOTS_KEEP:]
    for (k,) in old:
        kv_set(con, k, "")
    return sid


def shots(sid: str, con=None) -> list[str]:
    return json.loads(kv_get(con or db(), f"digest_shots:{sid}", "") or "[]")


def flush(con=None) -> int:
    """Отправить накопленное. Возвращает число сообщений (0 — нечего)."""
    from aa import telegram
    from aa.apply import webforms
    con = con or db()
    data = take(con)
    n = 0
    if data.get("run"):
        from aa import report
        text, buttons = report.combined(data["run"], con)
        print(text)
        n += telegram.send(text, buttons) is not None
    text, buttons = webforms.digest_text(data.get("sent") or [], data.get("forms") or [], con)
    if text:
        n += telegram.send(text, buttons) is not None
    return n
