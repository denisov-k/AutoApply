"""Дешёвый предфильтр до ИИ: роль по названию, исключения, вилка ниже порога."""
from __future__ import annotations

import re

from aa.scoring import salary
from aa.core import Vacancy


def monthly_rub(v: Vacancy, cfg: dict) -> float | None:
    return salary.monthly_rub(v.salary_to or v.salary_from, v.currency, v.salary_period, cfg["salary"]["rates_to_rub"])


def prefilter(v: Vacancy, cfg: dict, include: bool = True) -> tuple[bool, str]:
    """Бесплатные проверки до ИИ. include=False: без регулярки title_include (её заменяет разбор названий
    моделью, aa/scoring/triage.py)."""
    f = cfg["filters"]
    title = v.title or ""
    haystack = title if v.source != "tg" else v.description[:1500]
    if f.get("exclude_employers") and re.search(f["exclude_employers"], f"{v.company} {v.description[:300] if v.source == 'tg' else ''}", re.I):
        return False, "текущий работодатель"
    if v.source != "tg" and f.get("title_exclude") and re.search(f["title_exclude"], title, re.I):
        return False, "роль не подходит (стоп-слово в названии)"
    if include and f.get("title_include") and not re.search(f["title_include"], haystack, re.I):
        return False, "роль не подходит (нет ключевых слов)"
    if v.source == "hh" and "got_response" in (v.extra.get("relations") or []):
        return False, "уже откликались"
    rub = monthly_rub(v, cfg)
    if rub is not None:
        # общий минимум рынка вакансии (по местной валюте; иначе из config.toml). Порог для руководящих ролей
        # и рынок вакансий в долларах и евро применяет Claude при оценке (aa/scoring/salary.py)
        floor = salary.floors(cfg, salary.market_of(None, v.currency))[0]
        if rub < floor:
            return False, f"вилка ниже порога (~{int(rub):,} ₽/мес)".replace(",", " ")
    return True, ""
