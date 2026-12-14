"""LinkedIn: гостевой поиск, без логина."""
from __future__ import annotations

import time
from typing import Iterator
from urllib.parse import quote_plus

from bs4 import BeautifulSoup

from aa.core import Vacancy
from aa.collectors.common import log
from aa.texttools import parse_money
from aa.web import http_client
def linkedin(queries: list[str], days: int) -> Iterator[Vacancy]:
    tpr = f"r{days * 86400}"
    with http_client() as c:
        for q in queries:
            url = ("https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
                   f"?keywords={quote_plus(q)}&location=Worldwide&f_WT=2&f_TPR={tpr}&start=0")
            r = c.get(url)
            if r.status_code != 200:
                log.warning("linkedin %r: HTTP %s", q, r.status_code)
                continue
            soup = BeautifulSoup(r.text, "html.parser")
            for card in soup.select("li"):
                base = card.select_one("[data-entity-urn]")
                link = card.select_one("a.base-card__full-link") or card.select_one("a")
                if not base or not link:
                    continue
                job_id = base["data-entity-urn"].split(":")[-1]
                title = card.select_one(".base-search-card__title")
                company = card.select_one(".base-search-card__subtitle")
                loc = card.select_one(".job-search-card__location")
                sal = card.select_one(".job-search-card__salary-info")
                lo, hi, cur, per = parse_money(sal.get_text(" ", strip=True) if sal else None)
                t = card.select_one("time")
                yield Vacancy(
                    id=f"linkedin:{job_id}", source="linkedin", url=link["href"].split("?")[0],
                    title=title.get_text(strip=True) if title else "", company=company.get_text(strip=True) if company else "",
                    salary_from=lo, salary_to=hi, currency=cur, salary_period=per,
                    location=loc.get_text(strip=True) if loc else "", remote=True,
                    posted_at=t.get("datetime", "") if t else "", extra={"needs_details": True, "job_id": job_id},
                )
            time.sleep(3)


def linkedin_details(v: Vacancy) -> Vacancy:
    with http_client() as c:
        r = c.get(f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{v.extra['job_id']}")
        if r.status_code == 200:
            soup = BeautifulSoup(r.text, "html.parser")
            body = soup.select_one(".show-more-less-html__markup") or soup.select_one(".description__text")
            if body:
                v.description = body.get_text("\n", strip=True)[:6000]
        time.sleep(2)
    return v
