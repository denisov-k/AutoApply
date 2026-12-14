"""Greenhouse (boards.greenhouse.io, job-boards.greenhouse.io)."""
from __future__ import annotations

import html
import re

from aa.core import strip_html
from aa.platforms import locations_note, slug_title

NAME = "greenhouse"
ID = "gh"
HOSTS = r"greenhouse\.io"
NOTES = """После отправки Greenhouse иногда просит код из письма («security code»): его достаёт
`python browser/fetch_code.py greenhouse --alnum` (раздел «Код подтверждения из письма»)."""


def feed(c, slug: str) -> tuple[str, list[dict]]:
    r = c.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
    r.raise_for_status()
    out = []
    for j in r.json().get("jobs", []):
        loc = (j.get("location") or {}).get("name") or ""
        out.append({"id": j["id"], "title": j.get("title") or "", "location": loc,
                    "remote": bool(re.search(r"remote|anywhere", loc, re.I)), "url": j.get("absolute_url") or "",
                    "apply_url": j.get("absolute_url") or "", "posted": j.get("updated_at") or "",
                    "description": "", "salary": None, "needs_details": True, "extra": {"job_id": j["id"]}})
    return slug_title(slug), out


def details(v):
    """Описание и вилку Greenhouse отдаёт только по одной вакансии."""
    from aa.collectors.common import http_client
    e = v.extra
    with http_client() as c:
        r = c.get(f"https://boards-api.greenhouse.io/v1/boards/{e['slug']}/jobs/{e['job_id']}", params={"pay_transparency": "true"})
        if r.status_code == 200:
            j = r.json()
            v.description = (locations_note(v) + strip_html(html.unescape(j.get("content") or "")))[:6000]
            for pr in j.get("pay_input_ranges") or []:
                if pr.get("min_cents"):
                    v.salary_from, v.salary_to = pr["min_cents"] / 100, (pr.get("max_cents") or 0) / 100 or None
                    v.currency, v.salary_period = pr.get("currency_type") or "USD", "year"
                    break
    e.pop("needs_details", None)
    return v
