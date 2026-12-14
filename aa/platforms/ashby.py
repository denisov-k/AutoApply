"""Ashby (jobs.ashbyhq.com)."""
from __future__ import annotations

from urllib.parse import unquote, urlparse

import httpx

from aa.texttools import strip_html
from aa.platforms import slug_title
from aa.texttools import parse_money
NAME = "ashby"
HOSTS = r"ashbyhq\.com"
DIRECT_FILL = True   # форму заполняет скрипт по листу ответов (browser/form_fill.mjs), проверено на живых формах
API = "https://api.ashbyhq.com/posting-api/job-board/{}"
NOTES = """Если после отправки Ashby пишет, что заявка отмечена как спам или не принята, защиту не обходить и не
отправлять повторно: сообщить в отчёте, форму оставить владельцу."""


def feed(c, slug: str) -> tuple[str, list[dict]]:
    r = c.get(API.format(slug), params={"includeCompensation": "true"})
    r.raise_for_status()
    out = []
    for j in r.json().get("jobs", []):
        if not j.get("isListed", True):
            continue
        locs = [j.get("location") or ""] + [x.get("location", "") for x in (j.get("secondaryLocations") or [])]
        comp = (j.get("compensation") or {}).get("compensationTierSummary") or ""
        lo, hi, cur, period = parse_money(comp)
        desc = j.get("descriptionPlain") or strip_html(j.get("descriptionHtml"))
        if comp:
            desc += f"\nCompensation: {comp}"
        out.append({"id": j.get("id"), "title": j.get("title") or "", "location": ", ".join(x for x in locs if x),
                    "remote": bool(j.get("isRemote")) or j.get("workplaceType") == "Remote",
                    "url": j.get("jobUrl") or "", "apply_url": j.get("applyUrl") or j.get("jobUrl") or "",
                    "posted": j.get("publishedAt") or "", "description": desc,
                    "salary": (lo, hi, cur, period) if (lo or hi) else None})
    return slug_title(slug), out


def alive(url: str) -> bool | None:
    """Страницу снятой вакансии Ashby всё равно отдаёт (пишет «Job not found» скриптом): спрашиваем API."""
    p = urlparse(url)
    parts = [x for x in p.path.split("/") if x]
    if (p.hostname or "").lower() != "jobs.ashbyhq.com" or len(parts) < 2:
        return None
    try:
        with httpx.Client(timeout=15) as c:
            jobs = c.get(API.format(unquote(parts[0]))).json().get("jobs")
    except Exception:  # noqa: BLE001 — API недоступен: «не знаю», проверка по ответу страницы
        return None
    if not isinstance(jobs, list):
        return None
    return any(parts[1] in (j.get("id") or "") or parts[1] in (j.get("jobUrl") or "") for j in jobs)
