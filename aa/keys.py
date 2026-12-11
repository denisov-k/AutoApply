"""Ключи бесплатных API, которые бот просит у владельца сам: в Telegram, когда источник понадобился.

Ключ проверяется запросом к сервису, хранится в secrets/<сервис>.json, сообщение с ключом удаляется из чата.
Напоминание о ключе не чаще раза в неделю. Новый сервис: добавить запись в SERVICES.
"""
from __future__ import annotations

import json
import os
import time

import httpx

from .core import SECRETS, db, kv_get, kv_set

SERVICES = {
    "superjob": {
        "title": "SuperJob",
        "why": "вакансии SuperJob (Россия)",
        "steps": "1. Войдите или зарегистрируйтесь на superjob.ru.\n"
                 "2. Откройте api.superjob.ru, раздел «Регистрация приложения», заполните название (любое) и сайт "
                 "(можно ссылку на этот проект: https://github.com/denisov-k/AutoApply).\n"
                 "3. Скопируйте Secret key (начинается с v3.) и пришлите его сюда одним сообщением.",
        "env": "SUPERJOB_KEY",
    },
}


def get(service: str) -> str | None:
    env = SERVICES[service].get("env")
    if env and os.environ.get(env):
        return os.environ[env]
    p = SECRETS / f"{service}.json"
    if p.exists():
        return json.loads(p.read_text()).get("key")
    return None


def remind(service: str) -> None:
    """Попросить ключ, не чаще раза в неделю."""
    con = db()
    if time.time() - float(kv_get(con, f"key_asked:{service}", "0") or 0) < 7 * 86400:
        return
    kv_set(con, f"key_asked:{service}", str(time.time()))
    ask(service)


def ask(service: str) -> None:
    from . import bot
    s = SERVICES[service]
    kv_set(db(), "await_edit", f"w:key_{service}")
    bot.send(f"🔑 Для источника «{s['why']}» нужен бесплатный ключ {s['title']}.\n{s['steps']}\n"
             "Ключ сохраню на сервере в secrets/, сообщение с ним удалю из чата. Не нужен этот источник: /setup "
             f"(и [boards] {service} = false в config.toml).")


def _check(service: str, key: str) -> bool:
    if service == "superjob":
        r = httpx.get("https://api.superjob.ru/2.0/vacancies/", params={"count": 1},
                      headers={"X-Api-App-Id": key}, timeout=30)
        return r.status_code == 200
    return True


def on_text(service: str, text: str) -> str:
    """Ответ владельца с ключом. Возвращает текст для бота."""
    key = text.strip().split()[0] if text.strip() else ""
    if not key or not _check(service, key):
        kv_set(db(), "await_edit", f"w:key_{service}")
        return f"{SERVICES[service]['title']} не принял ключ. Проверьте и пришлите ещё раз (или /setup, чтобы отменить)."
    p = SECRETS / f"{service}.json"
    p.write_text(json.dumps({"key": key}))
    p.chmod(0o600)
    return f"🔑 Ключ {SERVICES[service]['title']} сохранён, источник заработает со следующего поиска."
