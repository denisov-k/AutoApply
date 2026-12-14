"""Adzuna: официальный API, платный (25 тестовых запросов)."""
from __future__ import annotations

import time
from typing import Iterator

import httpx

from aa.core import Vacancy

from aa.texttools import strip_html
def adzuna(cfg: dict, days: int) -> Iterator[Vacancy]:
    """Adzuna: вакансии по странам из официального API. Ссылка ведёт через Adzuna к исходной вакансии
    (обычно сайт работодателя или агентства). Ключ бот просит сам (aa/scoring/salary.py)."""
    from aa.scoring.salary import ADZUNA, adzuna_key, search_queries, targets
    from aa.scoring.salary_dialog import remind_key
    b = cfg.get("boards", {})
    countries = [c.upper() for c in (b.get("adzuna_countries") or targets(cfg))]
    countries = [c for c in countries if c in ADZUNA]
    key = adzuna_key()
    if not key:
        if countries:
            remind_key(countries)
        return
    queries = b.get("adzuna_queries") or search_queries(cfg, True)
    with httpx.Client(timeout=30) as c:
        for cc in countries:
            for q in queries:
                for page in (1, 2):
                    r = c.get(f"https://api.adzuna.com/v1/api/jobs/{cc.lower()}/search/{page}",
                              params={"app_id": key[0], "app_key": key[1], "what": q, "results_per_page": 50,
                                      "max_days_old": days, "sort_by": "date"})
                    if r.status_code in (401, 403):
                        raise RuntimeError("Adzuna не принял ключ")
                    r.raise_for_status()
                    res = r.json().get("results") or []
                    for j in res:
                        real = str(j.get("salary_is_predicted")) != "1" and (j.get("salary_min") or j.get("salary_max"))
                        yield Vacancy(
                            id=f"adzuna:{cc}:{j.get('id')}", source="adzuna", url=j.get("redirect_url") or "",
                            title=strip_html(j.get("title") or ""), company=(j.get("company") or {}).get("display_name", ""),
                            location=", ".join(x for x in ((j.get("location") or {}).get("display_name", ""), cc) if x),
                            salary_from=j.get("salary_min") if real else None, salary_to=j.get("salary_max") if real else None,
                            currency=ADZUNA[cc] if real else None, salary_period="year",
                            description=strip_html(j.get("description") or "")[:6000], posted_at=j.get("created", ""),
                            extra={"apply_url": j.get("redirect_url"), "country": cc, "needs_details": True},
                        )
                    if len(res) < 50:
                        break
                    time.sleep(0.5)
