"""Раз в месяц: списки компаний на SmartRecruiters, Workable, Recruitee, Personio и Teamtailor из открытого архива
веба Common Crawl (index.commoncrawl.org, условия Common Crawl разрешают такое использование).

Из индекса последнего обхода берутся адреса страниц вакансий этих систем, из адреса выделяется slug компании.
Результат: work/ats_cc/<система>.json. Сами компании проверяет и добавляет в companies.txt
scripts/discover_companies.py (до CC_PER_RUN в неделю, только с подходящими вакансиями).
Индекс бывает медленным и отвечает 504: страницы запрашиваются с паузами и повторами.
Флаги: --ats recruitee (одна система), --max-pages N.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import time
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from aa.core import ROOT  # noqa: E402

log = logging.getLogger("aa.discover_ats_cc")
INDEX = "https://index.commoncrawl.org"
UA = "AutoApply (+https://github.com/denisov-k/AutoApply)"
OUT = ROOT / "work" / "ats_cc"
# система: (параметры запроса к индексу, откуда брать slug: поддомен или первый сегмент пути)
QUERIES = {
    "recruitee": ({"url": "recruitee.com", "matchType": "domain"}, "host"),
    "personio": ({"url": "jobs.personio.de", "matchType": "domain"}, "host"),
    "teamtailor": ({"url": "teamtailor.com", "matchType": "domain"}, "host"),
    "workable": ({"url": "apply.workable.com/", "matchType": "prefix"}, "path"),
    "smartrecruiters": ({"url": "jobs.smartrecruiters.com/", "matchType": "prefix"}, "path"),
}
SKIP = {"www", "api", "app", "apply", "career", "careers", "jobs", "help", "support", "status", "docs", "blog",
        "j", "oneclick-ui", "sr-jobs", "static", "assets", "cdn", "recruitee", "teamtailor", "personio", "login"}
SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{1,60}$")


def latest_index(c: httpx.Client) -> str:
    for attempt in range(5):
        try:
            return c.get(f"{INDEX}/collinfo.json", timeout=60).json()[0]["id"]
        except (httpx.HTTPError, ValueError, KeyError, IndexError) as e:
            log.info("список индексов: %s, повтор", type(e).__name__)
            time.sleep(20 * (attempt + 1))
    raise RuntimeError("index.commoncrawl.org не отвечает")


def get_page(c: httpx.Client, idx: str, params: dict, page: int) -> str | None:
    """Текст страницы индекса; None, если страниц больше нет."""
    for attempt in range(4):
        try:
            r = c.get(f"{INDEX}/{idx}-index", params={**params, "output": "json", "fl": "url", "page": page},
                      timeout=180)
        except httpx.HTTPError as e:
            log.info("страница %s: %s, повтор", page, type(e).__name__)
            time.sleep(15 * (attempt + 1))
            continue
        if r.status_code == 200:
            return r.text
        if r.status_code in (400, 404):
            return None   # страницы кончились
        log.info("страница %s: %s, повтор", page, r.status_code)
        time.sleep(15 * (attempt + 1))
    return ""


def slug_of(url: str, mode: str) -> str | None:
    p = urlparse(url)
    if mode == "host":
        s = (p.hostname or "").split(".")[0]
    else:
        seg = [x for x in p.path.split("/") if x]
        s = seg[0] if seg else ""
    return s if s and s.lower() not in SKIP and SLUG.match(s) else None


def harvest(c: httpx.Client, idx: str, ats: str, max_pages: int) -> set[str]:
    params, mode = QUERIES[ats]
    found: set[str] = set()
    for page in range(max_pages):
        text = get_page(c, idx, params, page)
        if text is None:
            break
        for line in text.splitlines():
            try:
                s = slug_of(json.loads(line)["url"], mode)
            except (ValueError, KeyError):
                continue
            if s:
                found.add(s)
        log.info("%s: страница %s, компаний %s", ats, page, len(found))
        time.sleep(3)   # индекс общий для всех: не нагружаем
    return found


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ats", choices=list(QUERIES))
    ap.add_argument("--max-pages", type=int, default=60)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    OUT.mkdir(parents=True, exist_ok=True)
    with httpx.Client(headers={"User-Agent": UA}, follow_redirects=True, timeout=60) as c:
        idx = latest_index(c)
        for ats in [args.ats] if args.ats else list(QUERIES):
            f = OUT / f"{ats}.json"
            old = set(json.loads(f.read_text(encoding="utf-8")).get("slugs", [])) if f.exists() else set()
            new = harvest(c, idx, ats, args.max_pages)
            slugs = sorted(old | new)
            f.write_text(json.dumps({"index": idx, "updated": date.today().isoformat(), "slugs": slugs},
                                    ensure_ascii=False), encoding="utf-8")
            log.info("%s: всего %s компаний (новых %s), индекс %s", ats, len(slugs), len(new - old), idx)


if __name__ == "__main__":
    main()
