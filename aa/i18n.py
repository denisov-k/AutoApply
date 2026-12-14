"""Язык интерфейса бота: каталоги переводов.

Строки интерфейса в коде написаны по-русски и обёрнуты в tr("Найдено {n} вакансий", n=5). Русский текст — ключ.
Каталог языка: {русский шаблон: перевод}. Его собирает build(): берёт все вызовы tr из кода, переводит недостающие
шаблоны моделью пачками и проверяет, что подстановки {..} и HTML-теги сохранились. Готовые каталоги лежат в
locales/<язык>.json (в репозитории), собранные на сервере в work/locales/<язык>.json. Перевод на лету не нужен:
сообщение собирается из уже переведённого шаблона мгновенно и без лимитов.
Шаблона нет в каталоге или перевод сломан: русский текст. Язык: kv ui_lang; /lang; при первом /start по Telegram.
Не переводятся данные (названия вакансий, письма, ответы Claude) и служебные тексты (причины отсева, ошибки).
"""
from __future__ import annotations

import ast
import json
import logging
import re
import threading
from pathlib import Path

from aa.core import ROOT, WORK_DIR, db, kv_get, kv_set
log = logging.getLogger("aa.i18n")
LANGS = {"ru": "Русский", "en": "English", "de": "Deutsch", "nl": "Nederlands", "pl": "Polski", "fr": "Français",
         "es": "Español", "it": "Italiano", "pt": "Português", "uk": "Українська", "kk": "Қазақша", "tr": "Türkçe"}
REPO_DIR = ROOT / "locales"
LOCAL_DIR = WORK_DIR / "locales"
SOURCES = ("aa", "scripts", "run.py")
BATCH = 60
PLACEHOLDER = re.compile(r"(?<!\{)\{([A-Za-z_]\w*)(?:![rsa])?(?::[^{}]*)?\}(?!\})")
TAG = re.compile(r"</?([a-z]+)[^>]*>")
PROMPT = """Translate the user-interface strings of a Telegram job-search bot from Russian into {lang_name} ({lang}).
Input: JSON object {{"<id>": "<Russian template>"}}. Output: JSON object with the same ids and translated templates.
Rules: keep every placeholder in curly braces exactly as is ({{n}}, {{p0}}, {{p1:,}}), keep doubled braces {{{{ }}}},
HTML tags and attributes, URLs, /commands (like /setup), @usernames, emojis, file paths, config keys and code.
Keep line breaks and leading/trailing spaces and punctuation. Short, natural UI style, the same tone (informal "you"
where the language has it). Answer only the JSON object.

{payload}"""
_cache: dict[str, tuple[float, dict]] = {}
catalog_lock = threading.Lock()


def lang(con=None) -> str:
    try:
        return kv_get(con or db(), "ui_lang", "") or "ru"
    except Exception:  # noqa: BLE001 — нет базы (скрипты, тесты): русский
        return "ru"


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


def _path(code: str) -> Path | None:
    for d in (LOCAL_DIR, REPO_DIR):
        p = d / f"{code}.json"
        if p.exists():
            return p
    return None


def catalog(code: str) -> dict:
    p = _path(code)
    if not p:
        return {}
    mtime = p.stat().st_mtime
    cached = _cache.get(code)
    if cached and cached[0] == mtime:
        return cached[1]
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except ValueError:
        data = {}
    _cache[code] = (mtime, data)
    return data


def N_(template: str) -> str:
    """Пометить строку для каталога без перевода (константы модуля). Перевод при показе: tr(константа)."""
    return template


def tr(template: str, **kw) -> str:
    """Строка интерфейса на языке пользователя. template: русский шаблон с {именами}."""
    code = lang()
    text = template
    if code != "ru":
        text = catalog(code).get(template) or template
    try:
        return text.format(**kw)
    except (KeyError, IndexError, ValueError):
        return template.format(**kw)


def placeholders_ok(src: str, dst: str) -> bool:
    """Перевод годится: те же подстановки и те же HTML-теги."""
    return (sorted(PLACEHOLDER.findall(src)) == sorted(PLACEHOLDER.findall(dst))
            and sorted(TAG.findall(src)) == sorted(TAG.findall(dst)))


def msgids() -> list[str]:
    """Все русские шаблоны из вызовов tr("...") и N_("...") в коде."""
    out: set[str] = set()
    files = []
    for s in SOURCES:
        p = ROOT / s
        files += [p] if p.is_file() else sorted(p.rglob("*.py"))
    for f in files:
        try:
            tree = ast.parse(f.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for n in ast.walk(tree):
            if (isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("tr", "N_") and n.args
                    and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str)):
                out.add(n.args[0].value)
    return sorted(out)


def missing(code: str) -> int:
    if code == "ru":
        return 0
    cat = catalog(code)
    return sum(1 for m in msgids() if m not in cat)
