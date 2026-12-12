"""Веб-поиск ИИ: свежие вакансии по критериям профиля через веб-поиск модели, для стран и профессий без своих источников.

ИИ ищет в интернете вакансии под criteria.md и страны профиля и возвращает прямые ссылки на страницы вакансий
(работодатель, агентство, доска). Дальше как у остальных: текст страницы по ссылке, разбор названий, оценка.
Только ссылки, которые модель видела в результатах поиска. Тратит лимиты, поэтому не чаще раза в EVERY_HOURS часов.
Включается сам для стран без своих источников (aa/sources.py) или [boards] websearch = true.
"""
from __future__ import annotations

import hashlib
import logging
import time
from typing import Iterator

from ..core import PROFILE, Vacancy, db, kv_get, kv_set

log = logging.getLogger("aa.websearch")
EVERY_HOURS = 20
MAX_ITEMS = 25
PROMPT = """Найди через веб-поиск свежие вакансии для кандидата с такими критериями (опубликованы за последние {days} дней,
ещё открытые). Страны поиска: {countries}. Ищи на сайтах работодателей и агентств, на досках вакансий этих стран, на
государственных порталах. Нужны страницы конкретных вакансий, не списки и не главные страницы.

===== criteria.md =====
{criteria}

Бери только ссылки, которые реально видел в результатах поиска, ничего не выдумывай. Не включай платные сервисы и
посредников с предоплатой. До {n} вакансий. Ответь только JSON-массивом:
[{{"title": "<название>", "company": "<работодатель или агентство>", "location": "<город, страна>",
   "url": "<ссылка на страницу вакансии>", "summary": "<1-2 предложения: условия, зарплата, жильё, если указаны>"}}]"""


def collect(cfg: dict, days: int) -> Iterator[Vacancy]:
    from .. import brain, llm
    con = db()
    if time.time() - float(kv_get(con, "websearch_at", "0") or 0) < EVERY_HOURS * 3600:
        return
    crit = PROFILE / "criteria.md"
    if not crit.exists():
        return
    countries = ", ".join(cfg.get("salary", {}).get("countries") or []) or "любые"
    kv_set(con, "websearch_at", str(time.time()))
    r = llm.run(PROMPT.format(days=max(days, 7), countries=countries, n=MAX_ITEMS,
                              criteria=crit.read_text(encoding="utf-8")[:5000]),
                "websearch", timeout=900, tools="WebSearch", check=False)
    try:
        items = brain._extract_json(r.text) if r.ok else []
    except Exception:  # noqa: BLE001
        items = []
    if not isinstance(items, list):
        log.warning("веб-поиск: нет списка (%s)", r.error[:200] if not r.ok else "не JSON")
        return
    for x in items[:MAX_ITEMS]:
        url = str((x or {}).get("url") or "")
        if not url.startswith("http"):
            continue
        yield Vacancy(id=f"web:{hashlib.sha1(url.encode()).hexdigest()[:16]}", source="web", url=url,
                      title=str(x.get("title") or "")[:200], company=str(x.get("company") or "")[:200],
                      location=str(x.get("location") or "")[:200], description=str(x.get("summary") or "")[:1000],
                      extra={"apply_url": url, "needs_details": True})

