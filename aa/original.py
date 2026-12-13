"""Оригинал вакансии у работодателя для ссылок агрегаторов (Adzuna, Jooble и т.п.) и закрытых для сервера сайтов.

Ищется после оценки, только для вакансий, прошедших порог: сначала бесплатно по названию компании в карьерных
системах, которые бот читает (Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Recruitee, Personio,
Teamtailor), затем одним веб-поиском ИИ. Нашёлся: отклик идёт на странице работодателя (обычно её отправит
сервер). Не нашёлся: у работодателя вакансии нет, скорее всего она закрыта или есть только у агентства.
"""
from __future__ import annotations

import logging
import re
from urllib.parse import urlparse

import httpx

from .core import Vacancy

log = logging.getLogger("aa.original")
# Агрегаторы с переходом: отклик не у них, а у работодателя (площадки с откликом внутри: collectors/common.PLATFORM_RE)
AGGREGATOR_RE = re.compile(r"(^|\.)(adzuna\.[a-z.]+|jooble\.[a-z.]+|careerjet\.[a-z.]+|talent\.com|jobrapido\.[a-z.]+|"
                           r"jobijoba\.[a-z.]+|jobted\.[a-z.]+|jobsora\.[a-z.]+|whatjobs\.[a-z.]+|mitula\.[a-z.]+|"
                           r"neuvoo\.[a-z.]+|trovit\.[a-z.]+)$", re.I)
# Страницы-перепосты (каналы выкладывают туда полный текст): сама ссылка на отклик внутри страницы
REPOST_RE = re.compile(r"(^|\.)(teletype\.in|telegra\.ph|notion\.site|graph\.org)$", re.I)
# Карьерные системы и страницы вакансий работодателей: такую ссылку со страницы-перепоста берём как оригинал
ATS_HOST_RE = re.compile(r"(^|\.)(greenhouse\.io|lever\.co|ashbyhq\.com|smartrecruiters\.com|workable\.com|recruitee\.com|"
                         r"personio\.(de|com)|teamtailor\.com|bamboohr\.com|myworkdayjobs\.com|breezy\.hr|"
                         r"jobvite\.com|icims\.com|workforcenow\.adp\.com|pinpointhq\.com|join\.com)$", re.I)
API = {   # остальные системы: collectors/ats.ATS_FEED
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{}/jobs",
    "lever": "https://api.lever.co/v0/postings/{}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{}",
    "bamboohr": "https://{}.bamboohr.com/careers/list",
}
LEGAL = re.compile(r"\b(gmbh|ag|se|kg|bv|nv|inc|llc|ltd|limited|plc|sa|sas|srl|spa|oy|ab|as|aps|co|corp|group|holding|"
                   r"technologies|technology|labs?|production|services|solutions|international)\b", re.I)
TITLE_NOISE = re.compile(r"\((?:[mwfdx]\s*/\s*){1,3}[mwfdx]\)|\b[mwfdx]/[mwfdx]/[mwfdx]\b|\(all genders?\)|[|–—\-,/()]", re.I)
PROMPT = """Найди через веб-поиск оригинал этой вакансии на сайте работодателя или в его карьерной системе
(Greenhouse, Lever, Workday, Personio, Recruitee, SmartRecruiters, собственная страница вакансий и т.п.).
Агрегаторы и доски вакансий (Adzuna, Indeed, LinkedIn, Glassdoor, Jooble, StepStone и т.п.) не подходят.

Компания: {company}
Вакансия: {title}
Место: {location}

Бери только адрес, который реально видел в результатах поиска. Если вакансии у работодателя нет (закрыта или
её публикует только агентство), верни пустую строку. Ответь только JSON: {{"url": "<адрес или пустая строка>"}}"""


def needed(v: Vacancy) -> bool:
    """Ссылка ведёт на агрегатор или на сайт, который не пускает сервер."""
    url = v.extra.get("apply_url") or v.url
    host = (urlparse(url or "").hostname or "").lower()
    if AGGREGATOR_RE.search(host) or REPOST_RE.search(host):
        return True
    from . import webforms
    from .core import db
    return webforms.site_blocked(db(), url)


def _slugs(company: str) -> list[str]:
    name = re.sub(r"\(.*?\)", " ", company or "")
    name = LEGAL.sub(" ", name.replace(".", "")).lower()
    words = re.findall(r"[a-z0-9]+", name.replace("&", " and "))
    if not words:
        return []
    out = ["".join(words), "-".join(words), "".join(words[:2]), "-".join(words[:2]), words[0]]
    return list(dict.fromkeys(s for s in out if len(s) >= 3))


def _tokens(title: str) -> set[str]:
    return {w for w in re.findall(r"\w+", TITLE_NOISE.sub(" ", title.lower())) if len(w) > 1}


def _same(a: str, b: str) -> bool:
    ta, tb = _tokens(a), _tokens(b)
    return bool(ta) and len(ta & tb) / len(ta) >= 0.75


def _jobs(c: httpx.Client, kind: str, slug: str) -> list[tuple[str, str]]:
    """[(название, ссылка на вакансию)] компании в карьерной системе."""
    from .collectors.ats import ATS_FEED, ats_feed
    if kind in ATS_FEED:
        _, jobs = ats_feed(c, kind, slug)
        return [(j.get("title") or "", j.get("apply_url") or j.get("url") or "") for j in jobs]
    r = c.get(API[kind].format(slug))
    if r.status_code != 200:
        return []
    d = r.json()
    if kind == "bamboohr":
        return [(j.get("jobOpeningName") or "", f"https://{slug}.bamboohr.com/careers/{j.get('id')}")
                for j in d.get("result") or [] if j.get("id")]
    jobs = d if isinstance(d, list) else d.get("jobs", [])
    return [(j.get("title") or j.get("text") or "", j.get("absolute_url") or j.get("hostedUrl") or j.get("jobUrl") or "")
            for j in jobs]


def from_ats(company: str, title: str) -> str:
    """Бесплатный поиск: та же вакансия в карьерной системе компании (slug из названия компании)."""
    from .collectors.ats import ATS_FEED
    kinds = list(API) + [k for k in ATS_FEED if k not in API]
    with httpx.Client(timeout=15, follow_redirects=True) as c:
        for slug in _slugs(company):
            for kind in kinds:
                try:
                    for t, url in _jobs(c, kind, slug):
                        if url and _same(title, t) and alive(url):
                            return url
                except Exception:  # noqa: BLE001 — нет такой компании в этой системе
                    continue
    return ""


def from_search(v: Vacancy) -> str | None:
    """Адрес оригинала, "" — поиск его не нашёл, None — поиск не удался (ИИ недоступен)."""
    from . import brain, llm
    r = llm.run(PROMPT.format(company=v.company, title=v.title, location=v.location), "original", timeout=300,
                tools="WebSearch", check=False)
    if not r.ok:
        return None
    try:
        url = str((brain._extract_json(r.text) or {}).get("url") or "")
    except Exception:  # noqa: BLE001
        return ""
    host = (urlparse(url).hostname or "").lower()
    from .collectors.common import PLATFORM_RE
    if not url.startswith("http") or AGGREGATOR_RE.search(host) or PLATFORM_RE.search(host):
        return ""
    return url if alive(url) else ""


def from_page(url: str) -> str | None:
    """Страница-перепост (teletype и т.п.): первая ссылка на карьерную систему работодателя, если вакансия там жива.
    "-" — ссылка есть, но вакансия снята; "" — ссылки нет; None — страница не открылась."""
    try:
        with httpx.Client(timeout=20, follow_redirects=True) as c:
            r = c.get(url)
        if r.status_code != 200:
            return None
        page = r.text
    except Exception:  # noqa: BLE001
        return None
    for href in dict.fromkeys(re.findall(r'href="(https?://[^"]+)"', page)):
        href = href.replace("&amp;", "&")
        if ATS_HOST_RE.search((urlparse(href).hostname or "").lower()):
            return href if alive(href) else "-"
    return ""


def _ashby_alive(url: str) -> bool | None:
    """Ashby отдаёт страницу и для снятой вакансии (пишет «Job not found» скриптом): спрашиваем её API."""
    p = urlparse(url)
    parts = [x for x in p.path.split("/") if x]
    if (p.hostname or "").lower() != "jobs.ashbyhq.com" or len(parts) < 2:
        return None
    from urllib.parse import unquote
    try:
        with httpx.Client(timeout=15) as c:
            jobs = c.get(API["ashby"].format(unquote(parts[0]))).json().get("jobs")
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(jobs, list):
        return None
    return any(parts[1] in (j.get("id") or "") or parts[1] in (j.get("jobUrl") or "") for j in jobs)


def alive(url: str) -> bool:
    """Страница вакансии открывается: не 404/410 и не переброс на главную или на другой сайт (так ATS
    показывают снятую вакансию). Сеть недоступна или 403: считаем живой, проверит браузер."""
    ashby = _ashby_alive(url)
    if ashby is not None:
        return ashby
    try:
        with httpx.Client(timeout=15, follow_redirects=True) as c:
            r = c.get(url)
    except Exception:  # noqa: BLE001
        return True
    if r.status_code in (404, 410):
        return False
    a, b = urlparse(url), urlparse(str(r.url))
    return not (r.history and (a.hostname != b.hostname or b.path.strip("/") == ""))


def check_queue(con) -> list[str]:
    """Вакансии в очереди форм, которые работодатель снял: ссылка на карьерную систему не открывается (или Ashby
    её больше не отдаёт), или страница-перепост ведёт на снятую. Агрегаторы и закрытые для сервера сайты не трогаем:
    там «не открылось» не значит «закрыта». Возвращает названия снятых."""
    import json
    from .core import set_status
    gone = []
    for r in con.execute("SELECT id, title, company, url, extra FROM vacancies WHERE status='queued' AND source!='hh'").fetchall():
        url = json.loads(r["extra"] or "{}").get("apply_url") or r["url"] or ""
        host = (urlparse(url).hostname or "").lower()
        if ATS_HOST_RE.search(host):
            dead = not alive(url)
        elif REPOST_RE.search(host):
            dead = from_page(url) == "-"
        else:
            continue
        if dead:
            set_status(con, r["id"], "skipped", "вакансия снята у работодателя (ежедневная проверка очереди)")
            gone.append(f"{r['title']} — {r['company'] or ''}".strip(" —"))
    return gone


def resolve(v: Vacancy) -> str | None:
    """Адрес оригинала; "" — вакансии у работодателя нет (снята или только у агентства); None — проверить не
    удалось: страница закрыта для сервера, а поиск ничего не дал или не сработал. Тогда её откроет браузер владельца."""
    url = v.extra.get("apply_url") or v.url or ""
    host = (urlparse(url).hostname or "").lower()
    unsure = False
    if REPOST_RE.search(host):
        found = from_page(url)
        if found:
            return "" if found == "-" else found
        unsure = found is None
    elif not AGGREGATOR_RE.search(host):
        unsure = True   # сайт работодателя или доска, закрытые для сервера: «не нашли» не значит «закрыта»
    if not v.company or not v.title:
        return None if unsure else ""
    found = from_ats(v.company, v.title) or from_search(v)
    if found:
        return found
    return None if (unsure or found is None) else ""
