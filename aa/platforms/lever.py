"""Lever (jobs.lever.co)."""
from __future__ import annotations

import re
from datetime import datetime, timezone

from aa.texttools import strip_html
from aa.platforms import slug_title

NAME = "lever"
HOSTS = r"lever\.co"
DIRECT_FILL = True   # форму заполняет скрипт по листу ответов (browser/form_fill.mjs), проверено на живых формах
PERIOD = {"per-year-salary": "year", "per-month-salary": "month", "per-hour-wage": "hour"}


def _ms_iso(ms) -> str:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).isoformat()
    except (TypeError, ValueError):
        return ""


def feed(c, slug: str) -> tuple[str, list[dict]]:
    r = c.get(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"})
    r.raise_for_status()
    out = []
    for j in r.json():
        cat = j.get("categories") or {}
        loc = cat.get("location") or ", ".join(cat.get("allLocations") or [])
        desc = (j.get("descriptionPlain") or "") + "\n" + "\n".join(
            f"{x.get('text')}:\n{strip_html(x.get('content'))}" for x in (j.get("lists") or []))
        sal = j.get("salaryRange") or {}
        salary = (sal.get("min"), sal.get("max"), sal.get("currency"), PERIOD.get(sal.get("interval"), "year"))
        out.append({"id": j["id"], "title": j.get("text") or "", "location": loc,
                    "remote": (j.get("workplaceType") == "remote") or bool(re.search(r"remote", loc, re.I)),
                    "url": j.get("hostedUrl") or "", "apply_url": j.get("applyUrl") or j.get("hostedUrl") or "",
                    "posted": _ms_iso(j.get("createdAt")), "description": desc, "salary": salary})
    return slug_title(slug), out
