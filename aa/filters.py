"""Дешёвый предфильтр до ИИ: роль по названию, исключения, вилка ниже порога."""
from __future__ import annotations

import re
import time

from .core import Vacancy

_FLOOR: list = [0.0, 0]   # (когда прочитан, общий минимум): prefilter зовут на каждую вакансию


def _min_rub(cfg: dict) -> int:
    if time.time() - _FLOOR[0] > 60:
        from .salary import floors
        _FLOOR[:] = [time.time(), floors(cfg)[0]]
    return _FLOOR[1]


def monthly_rub(v: Vacancy, cfg: dict) -> float | None:
    top = v.salary_to or v.salary_from
    if not top or not v.currency:
        return None
    rate = cfg["salary"]["rates_to_rub"].get(v.currency.upper())
    if rate is None:
        return None
    amount = float(top)
    if v.salary_period == "year":
        amount /= 12
    elif v.salary_period == "hour":
        amount *= 160
    return amount * rate


def prefilter(v: Vacancy, cfg: dict) -> tuple[bool, str]:
    f = cfg["filters"]
    title = v.title or ""
    haystack = title if v.source != "tg" else v.description[:1500]
    if re.search(f["exclude_employers"], f"{v.company} {v.description[:300] if v.source == 'tg' else ''}", re.I):
        return False, "текущий работодатель"
    if v.source != "tg" and re.search(f["title_exclude"], title, re.I):
        return False, "роль не подходит (стоп-слово в названии)"
    if not re.search(f["title_include"], haystack, re.I):
        return False, "роль не подходит (нет ключевых слов)"
    if v.source == "hh" and "got_response" in (v.extra.get("relations") or []):
        return False, "уже откликались"
    rub = monthly_rub(v, cfg)
    if rub is not None:
        floor = _min_rub(cfg)   # порог для руководящих ролей применяет Claude при оценке (aa/salary.py)
        if rub < floor:
            return False, f"вилка ниже порога (~{int(rub):,} ₽/мес)".replace(",", " ")
    return True, ""
