"""Коллекторы вне hh: зарубежные remote-борды, Хабр Карьера, LinkedIn (гостевой поиск), публичные Telegram-каналы."""
from __future__ import annotations

import html
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Iterator
from urllib.parse import quote_plus

import feedparser
import httpx
from bs4 import BeautifulSoup

from .core import ROOT, Vacancy, strip_html

log = logging.getLogger("aa.boards")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0 Safari/537.36"


def _client() -> httpx.Client:
    return httpx.Client(headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9,ru;q=0.8"}, timeout=30, follow_redirects=True)


def _recent(ts: str | None, days: int) -> bool:
    if not ts:
        return True
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return True
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt >= datetime.now(timezone.utc) - timedelta(days=days)


def _parse_money(s: str | None) -> tuple[float | None, float | None, str | None, str]:
    """'$120k - $150k' / '$8,000/month' → (from, to, currency, period)."""
    if not s:
        return None, None, None, "month"
    cur = "USD" if "$" in s or "usd" in s.lower() else ("EUR" if "€" in s or "eur" in s.lower() else None)
    nums = []
    for m in re.finditer(r"(\d[\d,.\s]*)\s*(k)?", s, re.I):
        raw = re.sub(r"[,\s]", "", m.group(1))
        try:
            n = float(raw)
        except ValueError:
            continue
        if m.group(2):
            n *= 1000
        if n >= 100:
            nums.append(n)
    if not nums:
        return None, None, cur, "month"
    lo, hi = nums[0], (nums[1] if len(nums) > 1 else None)
    period = "year" if (hi or lo) > 30000 or re.search(r"year|annual|/yr|в год", s, re.I) else "month"
    if re.search(r"hour|/hr|в час", s, re.I):
        period = "hour"
    return lo, hi, cur, period


# --------------------------------------------------------------- Remotive (официальный API)

def remotive(days: int) -> Iterator[Vacancy]:
    with _client() as c:
        r = c.get("https://remotive.com/api/remote-jobs", params={"category": "software-dev", "limit": 200})
        r.raise_for_status()
        for j in r.json().get("jobs", []):
            if not _recent(j.get("publication_date"), days):
                continue
            lo, hi, cur, per = _parse_money(j.get("salary"))
            yield Vacancy(
                id=f"remotive:{j['id']}", source="remotive", url=j["url"], title=j["title"],
                company=j.get("company_name", ""), salary_from=lo, salary_to=hi, currency=cur, salary_period=per,
                location=j.get("candidate_required_location", ""), remote=True,
                description=strip_html(j.get("description"))[:6000], posted_at=j.get("publication_date", ""),
                extra={"via": "Remotive"},
            )


# --------------------------------------------------------------- RemoteOK (публичный JSON)

def remoteok(days: int) -> Iterator[Vacancy]:
    with _client() as c:
        r = c.get("https://remoteok.com/api")
        r.raise_for_status()
        for j in r.json()[1:]:
            if not _recent(j.get("date"), days):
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


# --------------------------------------------------------------- We Work Remotely (RSS)

WWR_FEEDS = [
    "https://weworkremotely.com/categories/remote-full-stack-programming-jobs.rss",
    "https://weworkremotely.com/categories/remote-front-end-programming-jobs.rss",
    "https://weworkremotely.com/categories/remote-management-and-finance-jobs.rss",
]


def weworkremotely(days: int) -> Iterator[Vacancy]:
    with _client() as c:
        for feed in WWR_FEEDS:
            try:
                r = c.get(feed)
                r.raise_for_status()
            except httpx.HTTPError as e:
                log.warning("wwr %s: %s", feed, e)
                continue
            for e in feedparser.parse(r.text).entries:
                published = e.get("published_parsed")
                ts = datetime(*published[:6], tzinfo=timezone.utc).isoformat() if published else ""
                if not _recent(ts, days):
                    continue
                company, _, title = (e.get("title") or "").partition(":")
                yield Vacancy(
                    id=f"wwr:{e.get('id') or e.get('link')}", source="wwr", url=e.get("link", ""),
                    title=title.strip() or company, company=company.strip() if title else "",
                    location=e.get("region", ""), remote=True,
                    description=strip_html(e.get("summary"))[:6000], posted_at=ts,
                )


# --------------------------------------------------------------- Himalayas (публичный API)

def himalayas(days: int) -> Iterator[Vacancy]:
    with _client() as c:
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
                if not _recent(ts, days):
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


# --------------------------------------------------------------- Хабр Карьера

def habr(queries: list[str], days: int) -> Iterator[Vacancy]:
    with _client() as c:
        for q in queries:
            r = c.get("https://career.habr.com/api/frontend/vacancies",
                      params={"q": q, "remote": "true", "sort": "date", "type": "all", "page": 1})
            if r.status_code != 200:
                log.warning("habr %r: HTTP %s", q, r.status_code)
                continue
            for j in r.json().get("list", []):
                ts = (j.get("publishedDate") or {}).get("date")
                if not _recent(ts, days):
                    continue
                sal = j.get("salary") or {}
                yield Vacancy(
                    id=f"habr:{j['id']}", source="habr", url=f"https://career.habr.com{j.get('href', '')}",
                    title=j.get("title", ""), company=(j.get("company") or {}).get("title", ""),
                    salary_from=sal.get("from"), salary_to=sal.get("to"), currency=(sal.get("currency") or "rur").upper(),
                    location=", ".join(l.get("title", "") for l in j.get("locations") or []), remote=bool(j.get("remoteWork")),
                    description=", ".join(s.get("title", "") for s in j.get("skills") or []), posted_at=ts or "",
                    extra={"needs_details": True},
                )
            time.sleep(1.5)


def habr_details(v: Vacancy) -> Vacancy:
    with _client() as c:
        r = c.get(v.url)
        if r.status_code == 200:
            soup = BeautifulSoup(r.text, "html.parser")
            body = soup.select_one(".vacancy-description__text") or soup.select_one(".basic-section--appearance-vacancy-description")
            if body:
                v.description = (body.get_text("\n", strip=True)[:6000] + "\nНавыки: " + v.description)
    return v


# --------------------------------------------------------------- LinkedIn (гостевой поиск, без логина)

def linkedin(queries: list[str], days: int) -> Iterator[Vacancy]:
    tpr = f"r{days * 86400}"
    with _client() as c:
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
                lo, hi, cur, per = _parse_money(sal.get_text(" ", strip=True) if sal else None)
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
    with _client() as c:
        r = c.get(f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{v.extra['job_id']}")
        if r.status_code == 200:
            soup = BeautifulSoup(r.text, "html.parser")
            body = soup.select_one(".show-more-less-html__markup") or soup.select_one(".description__text")
            if body:
                v.description = body.get_text("\n", strip=True)[:6000]
        time.sleep(2)
    return v


# --------------------------------------------------------------- Telegram: публичные каналы через t.me/s

def tg_channels(cfg: dict) -> list[str]:
    p = ROOT / cfg["telegram"]["channels_file"]
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip().lstrip("@")
        line = re.sub(r"^https?://t\.me/(s/)?", "", line).strip("/")
        if line:
            out.append(line)
    return out


CONTACT_RE = re.compile(r"(@[A-Za-z][\w]{4,31})|([\w.+-]+@[\w-]+\.[\w.]+)|(https?://t\.me/[\w/]+)")


def _tg_pages(c: httpx.Client, ch: str, days: int, max_pages: int = 8):
    """Листает t.me/s/<канал> назад (?before=<id>), пока посты свежее lookback."""
    before = None
    for _ in range(max_pages):
        url = f"https://t.me/s/{ch}" + (f"?before={before}" if before else "")
        try:
            r = c.get(url)
        except httpx.HTTPError as e:
            log.warning("tg %s: %s", ch, e)
            return
        if r.status_code != 200:
            log.warning("tg %s: HTTP %s", ch, r.status_code)
            return
        posts = BeautifulSoup(r.text, "html.parser").select(".tgme_widget_message")
        if not posts:
            return
        yield from posts
        ids = [int(p["data-post"].rsplit("/", 1)[-1]) for p in posts if p.get("data-post", "").rsplit("/", 1)[-1].isdigit()]
        oldest = posts[0].select_one("time[datetime]")
        if not ids or (oldest and not _recent(oldest.get("datetime"), days)):
            return
        before = min(ids)
        time.sleep(1)


def telegram(channels: list[str], days: int, max_posts: int) -> Iterator[Vacancy]:
    with _client() as c:
        for ch in channels:
            seen = 0
            for p in _tg_pages(c, ch, days):
                seen += 1
                if seen > max_posts:
                    break
                post_id = p.get("data-post", "")
                body = p.select_one(".tgme_widget_message_text")
                t = p.select_one("time[datetime]")
                ts = t.get("datetime", "") if t else ""
                if not body or not post_id or not _recent(ts, days):
                    continue
                text = body.get_text("\n", strip=True)
                if len(text) < 150:
                    continue
                hrefs = " ".join(a.get("href", "") for a in body.select("a"))
                contacts = [m.group(0) for m in CONTACT_RE.finditer(text + " " + hrefs)]
                first_line = html.unescape(text.split("\n", 1)[0])[:140]
                yield Vacancy(
                    id=f"tg:{post_id}", source="tg", url=f"https://t.me/{post_id}", title=first_line,
                    company="", description=text[:6000], posted_at=ts,
                    contact=", ".join(dict.fromkeys(contacts))[:300], extra={"channel": ch},
                )
            time.sleep(1.5)
