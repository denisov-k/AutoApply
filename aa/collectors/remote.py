"""Доски удалённой работы: Remotive, RemoteOK, We Work Remotely, Himalayas."""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Iterator

import feedparser
import httpx

from aa.core import Vacancy

from aa.texttools import strip_html
from aa.collectors.common import log
from aa.texttools import parse_money, is_recent
from aa.web import http_client
REMOTIVE_CATEGORY = "software-dev"


def remotive(days: int, category: str | None = None) -> Iterator[Vacancy]:
    """category: раздел Remotive (software-dev, design, marketing, ...); пустая строка = все разделы."""
    category = REMOTIVE_CATEGORY if category is None else category
    params = {"limit": 200, **({"category": category} if category else {})}
    with http_client() as c:
        r = c.get("https://remotive.com/api/remote-jobs", params=params)
        r.raise_for_status()
        for j in r.json().get("jobs", []):
            if not is_recent(j.get("publication_date"), days):
                continue
            lo, hi, cur, per = parse_money(j.get("salary"))
            yield Vacancy(
                id=f"remotive:{j['id']}", source="remotive", url=j["url"], title=j["title"],
                company=j.get("company_name", ""), salary_from=lo, salary_to=hi, currency=cur, salary_period=per,
                location=j.get("candidate_required_location", ""), remote=True,
                description=strip_html(j.get("description"))[:6000], posted_at=j.get("publication_date", ""),
                extra={"via": "Remotive"},
            )


def remoteok(days: int) -> Iterator[Vacancy]:
    with http_client() as c:
        r = c.get("https://remoteok.com/api")
        r.raise_for_status()
        for j in r.json()[1:]:
            if not is_recent(j.get("date"), days):
                continue
            yield Vacancy(
                id=f"remoteok:{j['id']}", source="remoteok", url=j.get("url") or j.get("apply_url", ""),
                title=j.get("position", ""), company=j.get("company", ""),
                salary_from=j.get("salary_min") or None, salary_to=j.get("salary_max") or None,
                currency="USD" if j.get("salary_min") else None, salary_period="year",
                location=j.get("location", ""), remote=True,
                description=strip_html(j.get("description"))[:6000], posted_at=j.get("date", ""),
                extra={"tags": j.get("tags", []), "apply_url": j.get("apply_url")},
            )


WWR_FEEDS = [
    "https://weworkremotely.com/categories/remote-full-stack-programming-jobs.rss",
    "https://weworkremotely.com/categories/remote-front-end-programming-jobs.rss",
    "https://weworkremotely.com/categories/remote-management-and-finance-jobs.rss",
]


def weworkremotely(days: int, feeds: list[str] | None = None) -> Iterator[Vacancy]:
    """feeds: категории WWR (remote-design-jobs) или полные URL RSS; по умолчанию WWR_FEEDS."""
    feeds = [f if f.startswith("http") else f"https://weworkremotely.com/categories/{f}.rss" for f in (feeds or WWR_FEEDS)]
    with http_client() as c:
        for feed in feeds:
            try:
                r = c.get(feed)
                r.raise_for_status()
            except httpx.HTTPError as e:
                log.warning("wwr %s: %s", feed, e)
                continue
            for e in feedparser.parse(r.text).entries:
                published = e.get("published_parsed")
                ts = datetime(*published[:6], tzinfo=timezone.utc).isoformat() if published else ""
                if not is_recent(ts, days):
                    continue
                company, _, title = (e.get("title") or "").partition(":")
                yield Vacancy(
                    id=f"wwr:{e.get('id') or e.get('link')}", source="wwr", url=e.get("link", ""),
                    title=title.strip() or company, company=company.strip() if title else "",
                    location=e.get("region", ""), remote=True,
                    description=strip_html(e.get("summary"))[:6000], posted_at=ts,
                )


def himalayas(days: int) -> Iterator[Vacancy]:
    with http_client() as c:
        for offset in (0, 20, 40, 60, 80):
            r = c.get("https://himalayas.app/jobs/api", params={"limit": 20, "offset": offset})
            if r.status_code != 200:
                log.warning("himalayas %s: HTTP %s", offset, r.status_code)
                return
            jobs = r.json().get("jobs", [])
            if not jobs:
                return
            for j in jobs:
                ts = j.get("pubDate")
                if isinstance(ts, (int, float)):
                    ts = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
                if not is_recent(ts, days):
                    continue
                lo_s, hi_s = j.get("minSalary"), j.get("maxSalary")
                # Himalayas иногда отдаёт годовую зарплату в тысячах (70 = 70k)
                if lo_s and lo_s < 1000:
                    lo_s, hi_s = lo_s * 1000, (hi_s * 1000 if hi_s else None)
                yield Vacancy(
                    id=f"himalayas:{j.get('guid') or j.get('applicationLink')}", source="himalayas",
                    url=j.get("applicationLink") or j.get("guid", ""), title=j.get("title", ""),
                    company=j.get("companyName", ""), salary_from=lo_s, salary_to=hi_s,
                    currency=j.get("currency") or ("USD" if j.get("minSalary") else None), salary_period="year",
                    location=", ".join(j.get("locationRestrictions") or []), remote=True,
                    description=strip_html(j.get("description") or j.get("excerpt"))[:6000], posted_at=ts or "",
                )
            time.sleep(1)
