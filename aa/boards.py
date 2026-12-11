"""Коллекторы вне hh: зарубежные remote-борды, Хабр Карьера, LinkedIn (гостевой поиск), публичные Telegram-каналы."""
from __future__ import annotations

import hashlib
import html
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Iterator
from urllib.parse import quote_plus, urlparse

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

REMOTIVE_CATEGORY = "software-dev"


def remotive(days: int, category: str | None = None) -> Iterator[Vacancy]:
    """category: раздел Remotive (software-dev, design, marketing, ...); пустая строка = все разделы."""
    category = REMOTIVE_CATEGORY if category is None else category
    params = {"limit": 200, **({"category": category} if category else {})}
    with _client() as c:
        r = c.get("https://remotive.com/api/remote-jobs", params=params)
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


def weworkremotely(days: int, feeds: list[str] | None = None) -> Iterator[Vacancy]:
    """feeds: категории WWR (remote-design-jobs) или полные URL RSS; по умолчанию WWR_FEEDS."""
    feeds = [f if f.startswith("http") else f"https://weworkremotely.com/categories/{f}.rss" for f in (feeds or WWR_FEEDS)]
    with _client() as c:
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
                yield from tg_parse_post(p, ch, ts)
            time.sleep(1.5)


# Текст ссылки, по которой откликаются: «Откликнуться тут», «Job Description & Apply», «Подробнее по ссылке».
TG_APPLY_RE = re.compile(r"отклик|apply|подробн|описание ваканси|ссылк|узнать больше|читать|смотреть|job description|details|read more|view|"
                         r"анкет|форм[аеу]\b|заполн|резюме", re.I)
TG_SKIP_HOSTS = re.compile(r"^(www\.)?(t\.me|telegram\.me|telegram\.org)$", re.I)
# ссылки в дайджесте, которые не вакансии
TG_NOT_TITLE = re.compile(r"больше ваканси|все ваканси|другие ваканси|more jobs|all jobs|подпис|канал|реклам", re.I)


TG_SHORT_POST = 700   # короче этого пост считается шапкой: описание дочитываем со страницы по ссылке


def _clean_url(u: str) -> str:
    """Убирает utm-метки: по ним удобнее сравнивать и не тащим трекинг в формы."""
    u = html.unescape(u or "").strip()
    if "?" not in u:
        return u
    base, _, q = u.partition("?")
    keep = [kv for kv in q.split("&") if kv and not kv.lower().startswith(("utm_", "ref=", "fbclid", "gclid"))]
    return base + ("?" + "&".join(keep) if keep else "")


def _tg_links(p, body) -> tuple[list[tuple[str, str]], str]:
    """Внешние ссылки поста (текст, url) без хэштегов и ссылок на Telegram, плюс ссылка из превью."""
    links, seen = [], set()
    for a in body.select("a[href]"):
        href = _clean_url(a.get("href", ""))
        if not href.startswith("http") or TG_SKIP_HOSTS.match(urlparse(href).netloc):
            continue
        if href in seen:
            continue
        seen.add(href)
        links.append((a.get_text(" ", strip=True), href))
    for m in re.finditer(r"https?://[^\s<>\"')]+", body.get_text(" ", strip=True)):  # адреса, написанные текстом
        href = _clean_url(m.group(0).rstrip(".,;"))
        if href not in seen and not TG_SKIP_HOSTS.match(urlparse(href).netloc):
            seen.add(href)
            links.append(("", href))
    pv = p.select_one("a.tgme_widget_message_link_preview[href]")
    preview = _clean_url(pv.get("href", "")) if pv else ""
    return links, preview


TG_POST_RE = re.compile(r"https?://t\.me/([A-Za-z][A-Za-z0-9_]{3,})/(\d+)/?(?:\?.*)?$")
TG_OPEN_RE = re.compile(r"открыть|ваканси|подробн|читать|смотреть|оригинал|источник|отклик|apply|details|read more|view", re.I)
TG_DIGEST_HEAD = re.compile(r"дайджест|подборк|━|^#", re.I)


def _tg_reposts(body, ch: str, post_id: str, ts: str) -> list[Vacancy]:
    """Ссылки «Открыть вакансию» на посты других каналов. Каждая даёт вакансию с id исходного поста
    (так она не задвоится, если тот канал тоже читаем); описание и контакт дочитывает tg_details."""
    rest = body.get_text("\n", strip=True)
    out, seen = [], set()
    for a in body.select("a[href]"):
        m = TG_POST_RE.match(a.get("href", ""))
        label = a.get_text(" ", strip=True)
        if not m or m.group(1).lower() == ch.lower() or not label or not TG_OPEN_RE.search(label):
            continue
        block, found, tail = rest.partition(label)
        if not found:
            continue
        rest = tail
        key = f"{m.group(1)}/{m.group(2)}"
        lines = [ln.strip() for ln in block.split("\n") if ln.strip()]
        title = ""
        for i, ln in enumerate(lines):   # название идёт после значка 📌, на той же или следующей строке
            if "📌" in ln:
                title = ln.replace("📌", "").strip() or (lines[i + 1] if i + 1 < len(lines) else "")
                lines = lines[i:]
                break
        title = title or next((ln for ln in lines if len(ln) >= 12 and not TG_DIGEST_HEAD.search(ln)), "")
        if not title or key in seen:
            continue
        seen.add(key)
        out.append(Vacancy(
            id=f"tg:{key}", source="tg", url=f"https://t.me/{key}", title=html.unescape(title)[:140], company="",
            description="\n".join(lines)[:1500], posted_at=ts, contact="",
            extra={"channel": m.group(1), "via": f"https://t.me/{post_id}", "tg_post": True, "needs_details": True},
        ))
    return out


def tg_post(key: str) -> Vacancy | None:
    """Один пост канала по адресу «канал/номер» (страница-виджет Telegram), разобранный как обычная вакансия."""
    ch = key.split("/", 1)[0]
    with _client() as c:
        r = c.get(f"https://t.me/{key}?embed=1", follow_redirects=True)
    p = BeautifulSoup(r.text, "html.parser").select_one(".tgme_widget_message[data-post]")
    if r.status_code != 200 or not p:
        return None
    got = [v for v in tg_parse_post(p, ch) if v.id == f"tg:{key}"]
    return got[0] if got else None


def tg_parse_post(p, ch: str, ts: str = "") -> list[Vacancy]:
    """Пост канала -> вакансии. Обычный пост даёт одну (со ссылкой на отклик в extra.apply_url),
    пост-дайджест (список вакансий ссылками) даёт по одной на каждую ссылку."""
    post_id = p.get("data-post", "")
    body = p.select_one(".tgme_widget_message_text")
    if not body or not post_id:
        return []
    text = body.get_text("\n", strip=True)
    links, preview = _tg_links(p, body)
    apply = [u for t, u in links if TG_APPLY_RE.search(t)]
    titled = [(t, u) for t, u in links if len(t) >= 12 and not TG_APPLY_RE.search(t) and not TG_NOT_TITLE.search(t)]
    if not apply:  # пост пересказывает вакансии из других каналов и ссылается на исходные посты
        reposts = _tg_reposts(body, ch, post_id, ts)
        if reposts:
            return reposts
    if not apply and len(titled) >= 3:  # дайджест
        out = []
        lines = text.split("\n")
        for t, u in titled:
            ctx = ""
            for i, ln in enumerate(lines):  # текст рядом со ссылкой: компания, формат, город
                if t[:25] in ln:
                    ctx = " ".join(lines[i:i + 3])[:300]
                    break
            key = hashlib.md5(u.encode()).hexdigest()[:8]
            out.append(Vacancy(
                id=f"tg:{post_id}#{key}", source="tg", url=u, title=html.unescape(t)[:140], company="",
                description=(ctx or t), posted_at=ts, contact="",
                extra={"channel": ch, "post": f"https://t.me/{post_id}", "apply_url": u, "digest": True, "needs_details": True},
            ))
        return out
    if len(text) < 150:
        return []
    hrefs = " ".join(a.get("href", "") for a in body.select("a"))
    contacts = [m.group(0) for m in CONTACT_RE.finditer(text + " " + hrefs)]
    extra = {"channel": ch}
    apply_url = apply[0] if apply else (links[0][1] if len(links) == 1 else preview)
    if apply_url:
        extra["apply_url"] = apply_url
        if len(text) < TG_SHORT_POST:  # в посте только шапка, само описание по ссылке («Смотреть вакансию»)
            extra["needs_details"] = True
    first_line = html.unescape(text.split("\n", 1)[0])[:140]
    return [Vacancy(
        id=f"tg:{post_id}", source="tg", url=f"https://t.me/{post_id}", title=first_line,
        company="", description=text[:6000], posted_at=ts,
        contact=", ".join(dict.fromkeys(contacts))[:300], extra=extra,
    )]


# Площадки, где отклик идёт внутри самой площадки. Их правила запрещают автоматизировать отклик (у Indeed прямо),
# поэтому такие вакансии бот не заполняет: готовит письмо и ответы, отправляет владелец (aa/webforms.py).
PLATFORM_RE = re.compile(r"(^|\.)(indeed\.[a-z.]+|linkedin\.com|adzuna\.[a-z.]+|stepstone\.[a-z.]+|glassdoor\.[a-z.]+|"
                         r"totaljobs\.com|monster\.[a-z.]+|reed\.co\.uk|xing\.com|superjob\.ru|trudvsem\.ru)$", re.I)


def platform_of(url: str | None) -> str | None:
    host = (urlparse(url or "").hostname or "").lower()
    return host if host and PLATFORM_RE.search(host) else None


def adzuna(cfg: dict, days: int) -> Iterator[Vacancy]:
    """Adzuna: вакансии по странам из официального API. Ссылка ведёт через Adzuna к исходной вакансии
    (обычно сайт работодателя или агентства). Ключ бот просит сам (aa/salary.py)."""
    from .salary import ADZUNA, _adzuna_key, _queries, remind_key, targets
    b = cfg.get("boards", {})
    countries = [c.upper() for c in (b.get("adzuna_countries") or targets(cfg))]
    countries = [c for c in countries if c in ADZUNA]
    key = _adzuna_key()
    if not key:
        if countries:
            remind_key(countries)
        return
    queries = b.get("adzuna_queries") or _queries(cfg, True)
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


def arbeitnow(cfg: dict, days: int, visa: bool = False) -> Iterator[Vacancy]:
    """Arbeitnow: Германия и ЕС, любые профессии, бесплатный публичный API без ключа (около 300 вакансий в сутки).
    Условия: не злоупотреблять, ссылка на сайт желательна; для коммерческого использования автор просит
    договориться об оплате (README, «Условия источников»). Лента общая на все профессии, поэтому роль
    фильтруется так же строго, как у сайтов компаний: ats_role_include / ats_role_exclude (AtsTitle)."""
    since = time.time() - days * 86400
    role = AtsTitle(cfg)
    with httpx.Client(timeout=30, headers={"User-Agent": "AutoApply (+https://github.com/denisov-k/AutoApply)"}) as c:
        for page in range(1, 8):   # 300 на странице, лента обновляется раз в час
            params = {"page": page}
            if visa:
                params["visa_sponsorship"] = "true"
            r = c.get("https://www.arbeitnow.com/api/job-board-api", params=params)
            r.raise_for_status()
            data = r.json().get("data") or []
            for j in data:
                ts = float(j.get("created_at") or 0)
                if (ts and ts < since) or not role.search(j.get("title") or ""):
                    continue
                yield Vacancy(
                    id=f"arbeitnow:{j.get('slug')}", source="arbeitnow", url=j.get("url") or "",
                    title=j.get("title") or "", company=j.get("company_name") or "", location=j.get("location") or "",
                    remote=bool(j.get("remote")),
                    description=(strip_html(j.get("description") or "") + "\n" + ", ".join(j.get("job_types") or []))[:6000],
                    posted_at=datetime.fromtimestamp(ts, timezone.utc).isoformat() if ts else "",
                    extra={"apply_url": j.get("url"), "tags": j.get("tags") or []},
                )
            if not data or min(float(j.get("created_at") or 0) for j in data) < since:
                break
            time.sleep(1)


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
    from . import keys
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


def click_details(v: Vacancy) -> Vacancy:
    """Вакансия по ссылке-переходу (Adzuna, письмо-рассылка): куда ведёт ссылка и полный текст, если страница
    его отдаёт. Отклик внутри площадки (Indeed и т.п.) помечается: его отправляет владелец."""
    v.extra.pop("needs_details", None)
    try:
        text, final = page_text(v.extra.get("apply_url") or v.url)
    except Exception:  # noqa: BLE001
        text, final = "", ""
    if final:
        v.extra["apply_url"] = final
    plat = platform_of(final or v.extra.get("apply_url") or v.url)
    if plat:
        v.extra["platform_apply"] = plat
    if len(text) >= 200:
        v.description = f"{v.description}\n\n{text}"[:6000]
    elif len(v.description) < 300:
        v.extra["thin"] = True
    return v


def page_text(url: str, limit: int = 6000) -> tuple[str, str]:
    """Текст страницы вакансии по ссылке (после редиректов) и её конечный адрес."""
    with _client() as c:
        r = c.get(url, follow_redirects=True)
    if r.status_code != 200:
        return "", url
    soup = BeautifulSoup(r.text, "html.parser")
    for s in soup.find_all("script", type="application/ld+json"):  # JobPosting: самое чистое описание
        try:
            data = json.loads(s.string or "")
        except ValueError:
            continue
        for d in (data if isinstance(data, list) else [data]):
            if isinstance(d, dict) and d.get("@type") == "JobPosting" and d.get("description"):
                org = (d.get("hiringOrganization") or {}).get("name", "") if isinstance(d.get("hiringOrganization"), dict) else ""
                desc = BeautifulSoup(html.unescape(d["description"]), "html.parser").get_text("\n", strip=True)
                return f"{d.get('title', '')}\n{org}\n{desc}"[:limit], _clean_url(str(r.url))
    for tag in soup(["script", "style", "nav", "header", "footer", "noscript", "svg", "form"]):
        tag.decompose()
    main = soup.find("main") or soup.find("article") or soup.body or soup
    return main.get_text("\n", strip=True)[:limit], _clean_url(str(r.url))


def tg_details(v: Vacancy) -> Vacancy:
    """Вакансия из дайджеста или короткий пост: описание берём со страницы по ссылке."""
    if v.extra.get("tg_post"):   # вакансия из пересказа: дочитываем исходный пост в его канале
        v.extra.pop("needs_details", None)
        src = tg_post(v.id.split(":", 1)[1])
        if src is None:
            v.extra["thin"] = True
            return v
        v.description = f"{v.title}\n\n{src.description}"[:6000]
        v.contact = src.contact
        if src.extra.get("apply_url"):
            v.extra["apply_url"] = src.extra["apply_url"]
        if src.extra.get("needs_details"):   # в исходном посте тоже только шапка и ссылка на описание
            v.extra["needs_details"] = True
            v.extra.pop("tg_post")
            return tg_details(v)
        return v
    text, final = page_text(v.extra.get("apply_url") or v.url)
    v.extra.pop("needs_details", None)
    if final:
        v.extra["apply_url"] = final
        if v.extra.get("digest"):   # у обычного поста адресом остаётся сам пост
            v.url = final
    if len(text) >= 200:
        v.description = f"{v.title}\n{v.description}\n\n{text}"[:6000]
    else:
        v.extra["thin"] = True  # страница не отдала описание (JS или защита): оценка только по названию
    return v


# --------------------------------------------------------------- Hacker News «Ask HN: Who is hiring?» (API Algolia)

def hn_hiring(days: int) -> Iterator[Vacancy]:
    """Ежемесячная ветка на HN: каждый корневой комментарий = вакансия, первая строка «Компания | Роль | Место | Деньги»."""
    with _client() as c:
        r = c.get("https://hn.algolia.com/api/v1/search_by_date",
                  params={"tags": "story,author_whoishiring", "query": "who is hiring", "hitsPerPage": 5})
        r.raise_for_status()
        threads = [h for h in r.json().get("hits", []) if "who is hiring" in (h.get("title") or "").lower()]
        for th in threads[:2]:   # текущий месяц и прошлый (в начале месяца ветка ещё пустая)
            if not _recent(th.get("created_at"), days + 31):
                continue
            item = c.get(f"https://hn.algolia.com/api/v1/items/{th['objectID']}").json()
            for ch in item.get("children") or []:
                text_html = ch.get("text") or ""
                if not text_html or not _recent(ch.get("created_at"), days):
                    continue
                first = html.unescape(re.split(r"<p>|\n", text_html, 1)[0])
                first = re.sub(r"<[^>]+>", "", first).strip()
                parts = [p.strip() for p in first.split("|")]
                company = parts[0][:80] if len(parts) > 1 else ""
                body = strip_html(html.unescape(text_html))
                remote = bool(re.search(r"\bremote\b", first, re.I))
                money = next((p for p in parts if re.search(r"[$€£]\s?\d", p)), None)
                if money and (";" in money or len(re.findall(r"[$€£]|usd|eur", money, re.I)) > 2):
                    money = None   # несколько вилок для разных стран: пусть разбирается ИИ по тексту
                lo, hi, cur, period = _parse_money(money)
                yield Vacancy(
                    id=f"hn:{ch['id']}", source="hn", url=f"https://news.ycombinator.com/item?id={ch['id']}",
                    title=first[:200], company=company, salary_from=lo, salary_to=hi, currency=cur, salary_period=period,
                    location=" | ".join(parts[2:4])[:120] if len(parts) > 2 else "", remote=remote,
                    description=body[:6000], posted_at=ch.get("created_at") or "",
                )


# --------------------------------------------------------------- getmatch (открытый API, только IT, с вилками)

def getmatch(days: int) -> Iterator[Vacancy]:
    with _client() as c:
        for page in range(12):
            r = None
            for attempt in range(3):
                r = c.get("https://getmatch.ru/api/offers", params={"p": 1, "pa": "all", "limit": 100, "offset": page * 100})
                if r.status_code == 200 and r.headers.get("content-type", "").startswith("application/json"):
                    break
                time.sleep(10 * (attempt + 1))
            else:
                log.warning("getmatch offset %s: HTTP %s", page * 100, r.status_code if r else "?")
                return
            offers = r.json().get("offers") or []
            if not offers:
                return
            for o in offers:
                if not o.get("is_active", True) or not _recent(o.get("published_at"), days):
                    continue
                loc = ", ".join(str(x.get("name") or x) if isinstance(x, dict) else str(x)
                                for x in (o.get("location_items") or []))
                req = str(o.get("location_requirements") or "")
                remote = bool(re.search(r"remote|удал", f"{loc} {req}", re.I))
                skills = ", ".join((s.get("name") or "") for s in (o.get("skills_objects") or []) if isinstance(s, dict))
                taxes = o.get("salary_taxes")
                desc = strip_html(o.get("description_html") or o.get("offer_description") or "")
                if skills:
                    desc += f"\nНавыки: {skills}"
                if o.get("salary_description"):
                    desc += f"\nЗарплата: {o['salary_description']}"
                if taxes:
                    desc += f"\nВилка указана {'на руки' if taxes == 'net' else 'до вычета налогов'}"
                yield Vacancy(
                    id=f"getmatch:{o['id']}", source="getmatch", url="https://getmatch.ru" + (o.get("url") or f"/vacancies/{o['id']}"),
                    title=html.unescape(o.get("position") or ""), company=(o.get("company") or {}).get("name", ""),
                    salary_from=o.get("salary_display_from"), salary_to=o.get("salary_display_to"),
                    currency=o.get("salary_currency") or ("RUB" if o.get("salary_display_from") else None), salary_period="month",
                    location=(loc + (f" ({req})" if req else ""))[:200], remote=remote,
                    description=desc[:6000], posted_at=o.get("published_at") or "",
                )
            time.sleep(3)


# --------------------------------------------------------------- CryptoJobsList (RSS; crypto.jobs отдаёт тот же фид)

def cryptojobslist(days: int) -> Iterator[Vacancy]:
    with _client() as c:
        r = c.get("https://cryptojobslist.com/rss")
        r.raise_for_status()
    feed = feedparser.parse(r.text)
    for e in feed.entries:
        ts = None
        if e.get("published_parsed"):
            ts = datetime(*e.published_parsed[:6], tzinfo=timezone.utc).isoformat()
        if not _recent(ts, days):
            continue
        title = e.get("title", "")
        company = e.get("author", "")
        m = re.search(r"-at-([a-z0-9-]+)$", e.get("link", ""))
        if not company and m:
            company = m.group(1).replace("-", " ").title()
        loc = e.get("media_location") or ""
        yield Vacancy(
            id=f"cjl:{e.get('id') or e.get('link')}", source="cryptojobslist", url=e.get("link", ""), title=title,
            company=company, location=str(loc)[:120], remote=bool(re.search(r"remote", f"{loc} {e.get('link', '')}", re.I)),
            description=strip_html(e.get("summary"))[:3000], posted_at=ts or "", extra={"needs_details": True},
        )


def cryptojobslist_details(v: Vacancy) -> Vacancy:
    with _client() as c:
        r = c.get(v.url)
        if r.status_code == 200:
            soup = BeautifulSoup(r.text, "html.parser")
            body = soup.select_one("[class*=jobDescription]") or soup.select_one("article") or soup.select_one("main")
            if body:
                v.description = body.get_text("\n", strip=True)[:6000] + "\n" + v.description[:500]
    v.extra.pop("needs_details", None)
    return v


# --------------------------------------------------------------- Карьерные страницы компаний (8 систем найма)

ATS_KINDS = ("greenhouse", "lever", "ashby", "smartrecruiters", "workable", "recruitee", "personio", "teamtailor")
ATS_LINE = re.compile(r"^(" + "|".join(ATS_KINDS) + r"):([A-Za-z0-9_.-]+)\s*(?:#\s*(.*))?$")


def ats_companies(cfg: dict) -> list[tuple[str, str, str]]:
    """companies.txt: строки «ashby:openai  # OpenAI». Возвращает [(ats, slug, имя)]."""
    p = ROOT / cfg.get("boards", {}).get("companies_file", "companies.txt")
    if not p.exists():
        p = ROOT / "companies.example.txt"   # свой список ещё не создан: берём пример из репозитория
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = ATS_LINE.match(line)
        if m:
            name = (m.group(3) or "").split("(")[0].strip() or m.group(2).replace("-", " ").title()
            out.append((m.group(1), m.group(2), name))
    return out


def _ms_iso(ms) -> str:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).isoformat()
    except (TypeError, ValueError):
        return ""


# У крупных компаний сотни вакансий, и \bai\b ловит «Account Executive, AI Native». По умолчанию берём только
# инженерные роли и роли руководителей разработки, без инфраструктуры, железа и research.
# Для другой профессии переопределите в [filters]: ats_role_include / ats_role_exclude ("" = не фильтровать).
ATS_ENG = (r"engineer|developer|\bdev\b|architect|\bcto\b|head of (engineering|development|ai|platform|product engineering)|"
                     r"tech(nical)? lead|team lead|engineering (manager|lead)|founding")
ATS_EXCLUDE = (r"infrastructure|reliability|kernel|compiler|hardware|silicon|datacenter|data center|network|"
                         r"firmware|embedded|research|scientist|security|solutions? (engineer|architect)|delivery|specialist|applied ai architect|consult|sales engineer|support engineer|"
                         r"forward.?deployed|deployment strategist|customer|\bios\b|android|mobile|data engineer|analytics engineer|"
                         r"\bml (engineer|infra|research|platform)|mlops|machine learning (engineer|research|infra)|\binfra\b|"
                         r"performance|gpu|inference|training|\bsre\b|devops|site reliability|operations engineer|"
                         r"developer relations|devrel|developer advocate|"
                         r"\bjava\b|golang|\bgo\b|rust|scala|c\+\+|\.net|intern|new grad|junior|recruit|"
                         r"account manager|cloud operator")


class AtsTitle:
    """Фильтр названий для карьерных страниц: title_include/exclude из конфига
    + ats_role_include/ats_role_exclude (по умолчанию ATS_ENG/ATS_EXCLUDE)."""

    def __init__(self, cfg: dict, title_re: str | None = None):
        f = cfg["filters"]
        self.inc = re.compile(title_re or f["title_include"], re.I)
        self.exc = re.compile(f["title_exclude"], re.I)
        eng, ex = f.get("ats_role_include"), f.get("ats_role_exclude")
        eng = ATS_ENG if eng is None else eng
        ex = ATS_EXCLUDE if ex is None else ex
        self.eng = re.compile(eng, re.I) if eng else None
        self.ex2 = re.compile(ex, re.I) if ex else None

    def search(self, t: str) -> bool:
        return bool(self.inc.search(t) and not self.exc.search(t)
                    and (self.eng is None or self.eng.search(t))
                    and (self.ex2 is None or not self.ex2.search(t)))


def ats_title_key(company: str, title: str) -> str:
    """Ключ для склейки одной вакансии, опубликованной по разным странам:
    «Senior Cloud Engineer - Product Metrics (EMEA Remote)» = «Senior Cloud Engineer - Product Metrics»."""
    # убираем только скобки с регионом: «(EMEA Remote)», «(US-East)»; «(Backend)» и «(Typescript)» оставляем
    t = re.sub(r"\([^)]*\b(remote|emea|amer|namer|apac|latam|us|usa|uk|eu|europe|hybrid|onsite|on-site|east|west|"
               r"anywhere|global|americas|canada|india|germany|london|singapore)\b[^)]*\)", " ", title.lower())
    t = re.sub(r"[^0-9a-z]+", " ", t).strip()
    return f"{company.lower()}|{t}"


def _locations_note(v: Vacancy) -> str:
    locs = v.extra.get("locations") or []
    return f"Locations (same role posted per country): {'; '.join(locs)}\n" if len(locs) > 1 else ""


def ats(cfg: dict, days: int, title_re: str) -> Iterator[Vacancy]:
    """Вакансии с карьерных страниц; одинаковые вакансии одной компании по разным странам склеиваются в одну.
    Представитель группы: вакансия с наименьшим id, чтобы от прогона к прогону он не менялся."""
    groups: dict[str, list[Vacancy]] = {}
    for v in _ats_raw(cfg, days, title_re):
        groups.setdefault(ats_title_key(v.company, v.title), []).append(v)
    for vs in groups.values():
        vs.sort(key=lambda x: x.id)
        v = vs[0]
        locs = []
        for x in vs:
            if x.location and x.location not in locs:
                locs.append(x.location)
        v.extra["locations"] = locs
        if len(vs) > 1:
            v.extra["also_ids"] = [x.id for x in vs[1:]]
            v.remote = any(x.remote for x in vs)
            v.location = "; ".join(locs)[:300]
            v.description = (_locations_note(v) + v.description)[:6000]
        yield v


def _ats_raw(cfg: dict, days: int, title_re: str) -> Iterator[Vacancy]:
    rx = AtsTitle(cfg, title_re)
    with _client() as c:
        for kind, slug, name in ats_companies(cfg):
            try:
                if kind == "greenhouse":
                    r = c.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
                    r.raise_for_status()
                    for j in r.json().get("jobs", []):
                        if not rx.search(j.get("title") or "") or not _recent(j.get("updated_at"), days):
                            continue
                        loc = (j.get("location") or {}).get("name") or ""
                        yield Vacancy(
                            id=f"ats:gh:{slug}:{j['id']}", source="ats", url=j.get("absolute_url") or "",
                            title=j.get("title", ""), company=name, location=loc,
                            remote=bool(re.search(r"remote|anywhere", loc, re.I)), posted_at=j.get("updated_at") or "",
                            extra={"ats": kind, "slug": slug, "job_id": j["id"], "apply_url": j.get("absolute_url"), "needs_details": True},
                        )
                elif kind == "lever":
                    r = c.get(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"})
                    r.raise_for_status()
                    for j in r.json():
                        ts = _ms_iso(j.get("createdAt"))
                        if not rx.search(j.get("text") or "") or not _recent(ts, days):
                            continue
                        cat = j.get("categories") or {}
                        loc = cat.get("location") or ", ".join(cat.get("allLocations") or [])
                        desc = (j.get("descriptionPlain") or "") + "\n" + "\n".join(
                            f"{x.get('text')}:\n{strip_html(x.get('content'))}" for x in (j.get("lists") or []))
                        sal = j.get("salaryRange") or {}
                        yield Vacancy(
                            id=f"ats:lever:{slug}:{j['id']}", source="ats", url=j.get("hostedUrl") or "",
                            title=j.get("text", ""), company=name, location=loc,
                            salary_from=sal.get("min"), salary_to=sal.get("max"), currency=sal.get("currency"),
                            salary_period={"per-year-salary": "year", "per-month-salary": "month", "per-hour-wage": "hour"}.get(sal.get("interval"), "year"),
                            remote=(j.get("workplaceType") == "remote") or bool(re.search(r"remote", loc, re.I)),
                            description=desc[:6000], posted_at=ts,
                            extra={"ats": kind, "slug": slug, "apply_url": j.get("applyUrl") or j.get("hostedUrl")},
                        )
                elif kind == "ashby":
                    r = c.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}", params={"includeCompensation": "true"})
                    r.raise_for_status()
                    for j in r.json().get("jobs", []):
                        if not j.get("isListed", True) or not rx.search(j.get("title") or "") or not _recent(j.get("publishedAt"), days):
                            continue
                        locs = [j.get("location") or ""] + [x.get("location", "") for x in (j.get("secondaryLocations") or [])]
                        loc = ", ".join(x for x in locs if x)
                        comp = (j.get("compensation") or {}).get("compensationTierSummary") or ""
                        lo, hi, cur, period = _parse_money(comp)
                        desc = (j.get("descriptionPlain") or strip_html(j.get("descriptionHtml")))
                        if comp:
                            desc += f"\nCompensation: {comp}"
                        yield Vacancy(
                            id=f"ats:ashby:{slug}:{j.get('id')}", source="ats", url=j.get("jobUrl") or "",
                            title=j.get("title", ""), company=name, location=loc,
                            salary_from=lo, salary_to=hi, currency=cur, salary_period=period,
                            remote=bool(j.get("isRemote")) or j.get("workplaceType") == "Remote",
                            description=desc[:6000], posted_at=j.get("publishedAt") or "",
                            extra={"ats": kind, "slug": slug, "apply_url": j.get("applyUrl") or j.get("jobUrl")},
                        )
                elif kind in ATS_FEED:
                    company, jobs = ats_feed(c, kind, slug)
                    for j in jobs:
                        if not rx.search(j["title"]) or not _recent(j["posted"], days):
                            continue
                        lo, hi, cur, per = j["salary"] or (None, None, None, "month")
                        extra = {"ats": kind, "slug": slug, "apply_url": j["apply_url"]}
                        if j.get("needs_details"):
                            extra.update(needs_details=True, ref=j.get("ref"))
                        yield Vacancy(
                            id=f"ats:{kind}:{slug}:{j['id']}", source="ats", url=j["url"], title=j["title"],
                            company=name if name != slug.replace("-", " ").title() else company,
                            location=j["location"], remote=j["remote"], salary_from=lo, salary_to=hi,
                            currency=cur, salary_period=per, description=j["description"][:6000],
                            posted_at=j["posted"], extra=extra)
            except Exception as e:  # noqa: BLE001
                log.warning("ats %s:%s: %s", kind, slug, e)
            time.sleep(0.5)


# Ещё пять систем найма: публичные выгрузки вакансий компании без ключа (проверено 11.12.2026).
# Отклик везде через форму на сайте системы, такие формы бот заполняет (aa/webforms.py).
ATS_FEED = {
    "smartrecruiters": "https://api.smartrecruiters.com/v1/companies/{}/postings",
    "workable": "https://apply.workable.com/api/v1/widget/accounts/{}?details=true",
    # С 10.02.2027 Recruitee требует ключ работодателя для /api/offers/ (XML-выгрузка без ключа, но её адрес
    # работодатель настраивает под каждую площадку, общего адреса нет). После этой даты ответ 401: см. log.
    "recruitee": "https://{}.recruitee.com/api/offers/",
    "personio": "https://{}.jobs.personio.de/xml",
    "teamtailor": "https://{}.teamtailor.com/jobs.rss",
}


def _rfc822(s: str) -> str:
    from email.utils import parsedate_to_datetime
    try:
        return parsedate_to_datetime(s).isoformat()
    except (TypeError, ValueError):
        return ""


def ats_feed(c: httpx.Client, kind: str, slug: str) -> tuple[str, list[dict]]:
    """Вакансии компании в одном виде: (название компании, [{id, title, location, remote, url, apply_url,
    posted, description, salary, needs_details}]). Для discover_companies и сбора."""
    import xml.etree.ElementTree as ET
    url = ATS_FEED[kind].format(slug)
    out: list[dict] = []
    if kind == "smartrecruiters":
        name = slug
        for offset in range(0, 1000, 100):   # у крупных компаний тысячи вакансий: не больше 10 страниц
            r = c.get(url, params={"limit": 100, "offset": offset})
            r.raise_for_status()
            d = r.json()
            for j in d.get("content") or []:
                loc = j.get("location") or {}
                name = (j.get("company") or {}).get("name") or name
                job_url = f"https://jobs.smartrecruiters.com/{slug}/{j.get('id')}"
                out.append({"id": j.get("id"), "title": j.get("name") or "",
                            "location": loc.get("fullLocation") or ", ".join(
                                x for x in (loc.get("city"), (loc.get("country") or "").upper()) if x),
                            "remote": bool(loc.get("remote")), "url": job_url, "apply_url": job_url,
                            "posted": j.get("releasedDate") or "", "description": "", "salary": None,
                            "ref": j.get("ref"), "needs_details": True})
            if offset + 100 >= int(d.get("totalFound") or 0):
                break
            time.sleep(0.3)
        return name, out
    r = c.get(url)
    if r.status_code == 401 and kind == "recruitee":
        raise RuntimeError("Recruitee требует ключ работодателя (с 10.02.2027 без ключа не отдаёт вакансии)")
    r.raise_for_status()
    if kind == "workable":
        d = r.json()
        for j in d.get("jobs") or []:
            loc = ", ".join(x for x in (j.get("city"), j.get("country")) if x)
            out.append({"id": j.get("shortcode"), "title": j.get("title") or "", "location": loc,
                        "remote": bool(j.get("telecommuting")), "url": j.get("url") or "",
                        "apply_url": j.get("application_url") or j.get("url") or "",
                        "posted": j.get("published_on") or j.get("created_at") or "",
                        "description": strip_html(j.get("description") or ""), "salary": None})
        return d.get("name") or slug, out
    if kind == "recruitee":
        d = r.json()
        name = slug
        for j in d.get("offers") or []:
            name = j.get("company_name") or name
            s = j.get("salary") or {}
            per = {"year": "year", "month": "month", "hour": "hour"}.get((s.get("period") or "").lower(), "month")
            sal = (s.get("min"), s.get("max"), s.get("currency"), per) if (s.get("min") or s.get("max")) else None
            out.append({"id": j.get("id"), "title": j.get("title") or "", "location": j.get("location") or "",
                        "remote": bool(j.get("remote")), "url": j.get("careers_url") or "",
                        "apply_url": j.get("careers_apply_url") or j.get("careers_url") or "",
                        "posted": (j.get("published_at") or "").replace(" UTC", "+00:00").replace(" ", "T"),
                        "description": strip_html((j.get("description") or "") + (j.get("requirements") or "")),
                        "salary": sal})
        return name, out
    if kind == "personio":
        root = ET.fromstring(r.content)
        name = slug
        for p in root.findall("position"):
            t = lambda tag: (p.findtext(tag) or "").strip()   # noqa: E731
            name = t("subcompany") or name
            desc = t("jobDescriptionCombined") or " ".join(
                (x.findtext("value") or "") for x in p.findall("jobDescriptions/jobDescription"))
            offices = [t("office")] + [(o.text or "").strip() for o in p.findall("additionalOffices/office")]
            job_url = t("applyUrl") or f"https://{slug}.jobs.personio.de/job/{t('id')}"
            out.append({"id": t("id"), "title": t("name"), "location": "; ".join(o for o in offices if o),
                        "remote": any("remote" in o.lower() for o in offices), "url": job_url, "apply_url": job_url,
                        "posted": t("createdAt"), "description": strip_html(desc), "salary": None})
        return name, out
    if kind == "teamtailor":
        root = ET.fromstring(r.content)
        ch = root.find("channel")
        name = slug
        for it in ch.findall("item") if ch is not None else []:
            vals = {c2.tag.split("}")[-1]: (c2.text or "").strip() for c2 in it}
            name = vals.get("company_name") or name
            locs = [" ".join((x.text or "").strip() for x in loc.iter() if x is not loc and (x.text or "").strip())
                    for loc in it.iter() if loc.tag.split("}")[-1] == "location"]
            out.append({"id": vals.get("guid") or vals.get("link"), "title": vals.get("title") or "",
                        "location": "; ".join(x for x in locs if x), "remote": vals.get("remoteStatus") in ("fully", "temporary"),
                        "url": vals.get("link") or "", "apply_url": vals.get("link") or "",
                        "posted": _rfc822(vals.get("pubDate") or ""), "description": strip_html(vals.get("description") or ""),
                        "salary": None})
        return name, out
    return slug, out


def sr_details(v: Vacancy) -> Vacancy:
    """SmartRecruiters отдаёт текст вакансии только по одной."""
    ref = v.extra.pop("ref", None)
    v.extra.pop("needs_details", None)
    if not ref:
        return v
    with _client() as c:
        r = c.get(ref)
        if r.status_code == 200:
            j = r.json()
            secs = ((j.get("jobAd") or {}).get("sections") or {})
            text = "\n\n".join(strip_html((secs.get(k) or {}).get("text") or "")
                                for k in ("companyDescription", "jobDescription", "qualifications", "additionalInformation"))
            v.description = text[:6000]
            if j.get("applyUrl"):
                v.extra["apply_url"] = j["applyUrl"]
    return v


def ats_details(v: Vacancy) -> Vacancy:
    """Greenhouse отдаёт описание только по одной вакансии."""
    e = v.extra
    if e.get("ats") == "smartrecruiters":
        return sr_details(v)
    if e.get("ats") == "greenhouse":
        with _client() as c:
            r = c.get(f"https://boards-api.greenhouse.io/v1/boards/{e['slug']}/jobs/{e['job_id']}", params={"pay_transparency": "true"})
            if r.status_code == 200:
                j = r.json()
                v.description = (_locations_note(v) + strip_html(html.unescape(j.get("content") or "")))[:6000]
                for pr in j.get("pay_input_ranges") or []:
                    if pr.get("min_cents"):
                        v.salary_from, v.salary_to = pr["min_cents"] / 100, (pr.get("max_cents") or 0) / 100 or None
                        v.currency, v.salary_period = pr.get("currency_type") or "USD", "year"
                        break
    e.pop("needs_details", None)
    return v
