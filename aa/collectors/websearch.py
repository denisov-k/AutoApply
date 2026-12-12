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
MAX_ITEMS = 20          # на один поиск
PARALLEL = 4            # одновременных поисков (больше: риск упереться в ограничение частоты запросов)
MAX_QUERIES = 10        # отдельных поисков за раз: по запросам профиля ([boards] websearch_queries, иначе запросы анкеты)
PROMPT = """Найди через веб-поиск свежие вакансии по запросу «{query}» (опубликованы за последние {days} дней, ещё открытые).
Страны поиска: {countries}. Ищи на сайтах работодателей и агентств, на досках вакансий этих стран, на государственных
порталах, на языке страны и на английском. Нужны страницы конкретных вакансий, не списки и не главные страницы.
Подходят только вакансии, которые соответствуют критериям кандидата ниже.

===== criteria.md =====
{criteria}

Бери только ссылки, которые реально видел в результатах поиска, ничего не выдумывай. Не включай платные сервисы и
посредников с предоплатой. До {n} вакансий. Ответь только JSON-массивом:
[{{"title": "<название>", "company": "<работодатель или агентство>", "location": "<город, страна>",
   "url": "<ссылка на страницу вакансии>", "summary": "<1-2 предложения: условия, зарплата, жильё, если указаны>"}}]"""


def _queries(cfg: dict) -> list[str]:
    b, sal = cfg.get("boards", {}), cfg.get("salary", {})
    qs = b.get("websearch_queries") or sal.get("queries") or b.get("adzuna_queries") or cfg.get("hh", {}).get("queries") or []
    out = []
    for q in qs:
        if isinstance(q, str) and q.strip() and q.strip().lower() not in {x.lower() for x in out}:
            out.append(q.strip())
    return out[:MAX_QUERIES] or ["работа по критериям кандидата"]


def collect(cfg: dict, days: int) -> Iterator[Vacancy]:
    """Отдельный веб-поиск по каждому запросу профиля; одинаковые ссылки склеиваются."""
    from .. import brain, llm
    con = db()
    if time.time() - float(kv_get(con, "websearch_at", "0") or 0) < EVERY_HOURS * 3600:
        return
    crit = PROFILE / "criteria.md"
    if not crit.exists():
        return
    countries = ", ".join(cfg.get("salary", {}).get("countries") or []) or "любые"
    criteria = crit.read_text(encoding="utf-8")[:4000]
    kv_set(con, "websearch_at", str(time.time()))
    seen: set[str] = set()

    def search(iq):
        i, query = iq
        r = llm.run(PROMPT.format(query=query, days=max(days, 7), countries=countries, n=MAX_ITEMS, criteria=criteria),
                    f"websearch{i}", timeout=900, tools="WebSearch", check=False)
        try:
            items = brain._extract_json(r.text) if r.ok else []
        except Exception:  # noqa: BLE001
            items = []
        if not isinstance(items, list):
            log.warning("веб-поиск «%s»: нет списка (%s)", query, r.error[:200] if not r.ok else "не JSON")
            items = []
        return query, items

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(PARALLEL) as pool:   # поиски независимы: по PARALLEL одновременно
        results = list(pool.map(search, enumerate(_queries(cfg))))
    for query, items in results:
        for x in items[:MAX_ITEMS]:
            url = str((x or {}).get("url") or "")
            if not url.startswith("http") or url in seen:
                continue
            seen.add(url)
            yield Vacancy(id=f"web:{hashlib.sha1(url.encode()).hexdigest()[:16]}", source="web", url=url,
                          title=str(x.get("title") or "")[:200], company=str(x.get("company") or "")[:200],
                          location=str(x.get("location") or "")[:200], description=str(x.get("summary") or "")[:1000],
                          extra={"apply_url": url, "needs_details": True, "web_query": query})
