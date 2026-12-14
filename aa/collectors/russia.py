"""Россия: «Работа России» (открытые данные Роструда) и SuperJob (официальный API)."""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Iterator

import httpx

from aa.core import Vacancy

from aa.texttools import strip_html
from aa import keys


def _queries_ru(cfg: dict) -> list[str]:
    return cfg.get("boards", {}).get("ru_queries") or cfg.get("hh", {}).get("queries") or []


def trudvsem(cfg: dict, days: int) -> Iterator[Vacancy]:
    """«Работа России» (trudvsem.ru): открытые данные Роструда, без ключа, около 460 тыс. вакансий.
    Условие: ссылка на trudvsem.ru (вакансия ведёт туда). Отклик: письмом на почту из контактов вакансии;
    без почты отклик на сайте через Госуслуги, его делает владелец."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    seen: set[str] = set()
    with httpx.Client(timeout=60, headers={"User-Agent": "AutoApply (+https://github.com/denisov-k/AutoApply)"}) as c:
        for q in _queries_ru(cfg):
            for page in range(10):
                r = c.get("http://opendata.trudvsem.ru/api/v1/vacancies",
                          params={"text": q, "limit": 100, "offset": page, "modifiedFrom": since})
                if r.status_code == 404:
                    break
                r.raise_for_status()
                items = ((r.json().get("results") or {}).get("vacancies") or [])
                for it in items:
                    j = it.get("vacancy") or {}
                    if j.get("id") in seen:
                        continue
                    seen.add(j.get("id"))
                    contacts = j.get("contact_list") or []
                    email = next((c2.get("contact_value") for c2 in contacts
                                  if "почт" in (c2.get("contact_type") or "").lower() and "@" in (c2.get("contact_value") or "")), "")
                    lo, hi = j.get("salary_min") or None, j.get("salary_max") or None
                    extra = {"apply_url": j.get("vac_url")}
                    if email:
                        extra["apply_email"] = email.strip()
                    yield Vacancy(
                        id=f"trudvsem:{j.get('id')}", source="trudvsem", url=j.get("vac_url") or "",
                        title=j.get("job-name") or "", company=(j.get("company") or {}).get("name") or "",
                        location=(j.get("region") or {}).get("name") or "", salary_from=lo, salary_to=hi,
                        currency="RUB" if (lo or hi) else None, salary_period="month",
                        remote="удал" in f"{j.get('schedule')} {j.get('employment')}".lower(),
                        description="\n".join(x for x in (
                            j.get("duty"), j.get("requirements"), f"Опыт: {(j.get('requirement') or {}).get('experience')} лет"
                            if (j.get("requirement") or {}).get("experience") else "", j.get("employment"), j.get("schedule")) if x)[:6000],
                        posted_at=j.get("date_modify") or j.get("creation-date") or "", contact=email.strip(), extra=extra)
                if len(items) < 100:
                    break
                time.sleep(0.5)


def superjob(cfg: dict, days: int) -> Iterator[Vacancy]:
    """SuperJob: официальный API, бесплатный ключ приложения (бот попросит сам, aa/keys.py), до 120 запросов
    в минуту, до 500 результатов на запрос. Отклик на superjob.ru делает владелец (отклик через API требует
    входа кандидата и правила его автоматизации не проверены)."""
    key = keys.get("superjob")
    if not key:
        keys.remind("superjob")
        return
    since = int(time.time() - days * 86400)
    with httpx.Client(timeout=30, headers={"X-Api-App-Id": key}) as c:
        for q in _queries_ru(cfg):
            for page in range(5):
                r = c.get("https://api.superjob.ru/2.0/vacancies/",
                          params={"keyword": q, "count": 100, "page": page, "date_published_from": since})
                if r.status_code in (401, 403):
                    raise RuntimeError("SuperJob не принял ключ (/setup, чтобы прислать новый)")
                r.raise_for_status()
                d = r.json()
                for j in d.get("objects") or []:
                    lo, hi = j.get("payment_from") or None, j.get("payment_to") or None
                    pub = j.get("date_published")
                    yield Vacancy(
                        id=f"superjob:{j.get('id')}", source="superjob", url=j.get("link") or "",
                        title=j.get("profession") or "", company=j.get("firm_name") or (j.get("client") or {}).get("title") or "",
                        location=(j.get("town") or {}).get("title") or "", salary_from=lo, salary_to=hi,
                        currency=(j.get("currency") or "rub").upper() if (lo or hi) else None, salary_period="month",
                        remote="удал" in ((j.get("place_of_work") or {}).get("title") or "").lower(),
                        description=strip_html(j.get("vacancyRichText") or j.get("candidat") or "")[:6000],
                        posted_at=datetime.fromtimestamp(pub, timezone.utc).isoformat() if pub else "",
                        extra={"apply_url": j.get("link")})
                if not d.get("more"):
                    break
                time.sleep(0.6)
