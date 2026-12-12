"""Язык интерфейса бота. Тексты в коде на русском; для другого языка бот переводит исходящее сообщение и подписи
кнопок быстрой моделью (Haiku) и кэширует перевод в базе (таблица i18n): постоянные тексты переводятся один раз.

Язык: kv ui_lang (по умолчанию ru). При первом /start берётся из настроек Telegram пользователя, дальше /lang.
Не удалось перевести (нет модели, лимиты) — уходит русский текст: бот продолжает работать.
Письма работодателям этот модуль не трогает: их язык выбирает оценка вакансии.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading

from .core import db, kv_get, kv_set

log = logging.getLogger("aa.i18n")
LANGS = {"ru": "Русский", "en": "English", "de": "Deutsch", "nl": "Nederlands", "pl": "Polski", "fr": "Français",
         "es": "Español", "it": "Italiano", "pt": "Português", "uk": "Українська", "kk": "Қазақша", "tr": "Türkçe"}
SCHEMA = "CREATE TABLE IF NOT EXISTS i18n (lang TEXT, h TEXT, text TEXT, PRIMARY KEY (lang, h))"
PROMPT = """Translate this Telegram bot message and its button labels from Russian into {lang_name} ({lang}).
Keep exactly as is: HTML tags and attributes, URLs, /commands (like /setup), @usernames, emojis, numbers, file paths,
code in <code> or <pre>, company names, vacancy titles and other proper names. Keep line breaks. Natural, short UI style.
Answer only JSON: {{"text": "<translated message>", "buttons": ["<translated label>", ...]}} (same number of buttons).

{payload}"""
_busy = threading.local()   # перевод вызывает модель, модель при сбое шлёт предупреждение: не переводить его снова


def lang(con=None) -> str:
    return kv_get(con or db(), "ui_lang", "") or "ru"


def set_lang(code: str, con=None) -> bool:
    code = (code or "").lower()[:2]
    if code not in LANGS:
        return False
    kv_set(con or db(), "ui_lang", code)
    return True


def detect(language_code: str | None, con=None) -> None:
    """Первый /start: язык из настроек Telegram, если пользователь ещё не выбирал."""
    con = con or db()
    if not kv_get(con, "ui_lang", "") and language_code:
        code = language_code.lower()[:2]
        kv_set(con, "ui_lang", code if code in LANGS else "en")


def translate(text: str, buttons: list[str] | None = None) -> tuple[str, list[str]]:
    """(текст, подписи кнопок) на языке интерфейса. Для ru или при сбое: как есть."""
    buttons = buttons or []
    code = lang()
    if code == "ru" or getattr(_busy, "on", False) or not (text or buttons):
        return text, buttons
    con = db()
    con.execute(SCHEMA)
    payload = json.dumps({"text": text, "buttons": buttons}, ensure_ascii=False)
    h = hashlib.sha1(payload.encode()).hexdigest()
    row = con.execute("SELECT text FROM i18n WHERE lang=? AND h=?", (code, h)).fetchone()
    if row:
        d = json.loads(row["text"])
        return d["text"], d["buttons"]
    _busy.on = True
    try:
        from . import brain, llm
        r = llm.run(PROMPT.format(lang_name=LANGS[code], lang=code, payload=payload), "i18n", timeout=120,
                    model="haiku", check=False, health_check=False)
        d = brain._extract_json(r.text) if r.ok else None
        if not isinstance(d, dict) or not isinstance(d.get("text"), str) or len(d.get("buttons") or []) != len(buttons):
            return text, buttons
        con.execute("INSERT OR REPLACE INTO i18n VALUES (?,?,?)", (code, h, json.dumps(d, ensure_ascii=False)))
        con.commit()
        return d["text"], list(d["buttons"])
    except Exception as e:  # noqa: BLE001
        log.warning("перевод: %s", e)
        return text, buttons
    finally:
        _busy.on = False
