"""Источники по стране пользователя: какие встроенные источники включаются сами, без правки config.toml.

Страны берутся из [salary] countries (config.toml или profile/search.toml активного профиля, его пишет анкета
/profile) и из /salary NL DE (kv salary_countries). Для каждой страны включаются бесплатные официальные источники, которые для неё есть
(COUNTRY_SOURCES). Если источнику нужен ключ, бот попросит его сам (aa/keys.py). Для остальных стран
остаются общие источники (сайты компаний, доски удалённой работы) и рассылки вакансий (/alerts find).
Выключить автоподключение: [boards] auto_by_country = false. Явное «источник = false» в [boards] важнее.
hh.ru работает отдельно (единственное исключение из правила «только официальный доступ»).
"""
from __future__ import annotations

import json

from aa.core import db, kv_get

def _country_sources() -> dict[str, list[str]]:
    from aa.collectors.registry import SOURCES
    out: dict[str, list[str]] = {}
    for s in SOURCES:
        for c in s.countries:
            out.setdefault(c, []).append(s.name)
    return out


COUNTRY_SOURCES = _country_sources()   # страны источников задаются в aa/collectors/registry.py (Source.countries)


def countries(cfg: dict, con=None) -> list[str]:
    con = con or db()
    out: list[str] = []
    for raw in (kv_get(con, "salary_countries", ""),):   # страны профиля приходят через search.toml ([salary] countries)
        try:
            out += json.loads(raw or "[]")
        except ValueError:
            pass
    out += cfg.get("salary", {}).get("countries", [])
    return sorted({c.upper() for c in out if isinstance(c, str) and len(c) == 2})




def auto(cfg: dict, con=None) -> set[str]:
    """Источники, которые включаются по странам пользователя."""
    if not cfg.get("boards", {}).get("auto_by_country", True):
        return set()
    cs = countries(cfg, con)
    return {s for c in cs for s in COUNTRY_SOURCES.get(c, [])}


def enabled(cfg: dict, src: str, auto_set: set[str]) -> bool:
    """Включён ли источник: явно в [boards] или по стране (если в [boards] он не выключен явно)."""
    b = cfg.get("boards", {})
    if src in b:
        return bool(b[src])
    return src in auto_set
