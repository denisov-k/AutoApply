"""Greenhouse (boards.greenhouse.io, job-boards.greenhouse.io)."""
from __future__ import annotations

import html
import logging
import re
from urllib.parse import parse_qs, urlparse

from aa.texttools import strip_html
from aa.platforms import locations_note, slug_title
from aa.web import http_client
log = logging.getLogger("aa.platforms.greenhouse")
NAME = "greenhouse"
ID = "gh"
HOSTS = r"greenhouse\.io"
DIRECT_FILL = True   # форму заполняет скрипт по листу ответов (browser/form_fill.mjs), проверено на живых формах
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


GH_TYPES = {"input_text": "text", "textarea": "textarea", "input_file": "file", "input_hidden": "",
            "multi_value_single_select": "select", "multi_value_multi_select": "multiselect"}


def _job_ref(url: str) -> tuple[str, str] | None:
    """(slug, id) из ссылки job-boards.greenhouse.io/<slug>/jobs/<id> или ...?gh_jid=<id>&for=<slug>."""
    u = urlparse(url or "")
    m = re.search(r"/([\w-]+)/jobs/(\d+)", u.path)
    if m:
        return m.group(1), m.group(2)
    q = parse_qs(u.query)
    if q.get("gh_jid") and q.get("for"):
        return q["for"][0], q["gh_jid"][0]
    return None


def _fields(questions: list, section: str = "") -> list[dict]:
    out = []
    for q in questions or []:
        for f in q.get("fields") or []:
            t = GH_TYPES.get(f.get("type") or "", "text")
            if not t or f.get("name") == "resume_text" or f.get("name") == "cover_letter_text":
                continue   # «вставить текстом» — запасной вариант к файлу
            out.append({"id": f.get("name") or "", "label": " ".join(html.unescape(q.get("label") or "").split()),
                        "type": t, "required": bool(q.get("required")), "section": section,
                        "options": [v.get("label") or "" for v in f.get("values") or []]})
    return out


def form_schema(url: str) -> list[dict] | None:
    """Поля формы из открытого API доски (questions=true): обычные вопросы, вопросы по месту, EEO и анкета."""
    ref = _job_ref(url)
    if not ref:
        return None
    with http_client() as c:
        r = c.get(f"https://boards-api.greenhouse.io/v1/boards/{ref[0]}/jobs/{ref[1]}", params={"questions": "true"})
    if r.status_code != 200:
        log.info("greenhouse form_schema %s: HTTP %s", url, r.status_code)
        return None
    j = r.json()
    out = _fields(j.get("questions")) + _fields(j.get("location_questions"), "location")
    for block in j.get("compliance") or []:
        out += _fields(block.get("questions"), "eeo")
    for q in (j.get("demographic_questions") or {}).get("questions") or []:
        out.append({"id": f"demographic_{q.get('id')}", "label": " ".join(html.unescape(q.get("label") or "").split()),
                    "type": "multiselect" if q.get("type") == "multi_value_multi_select" else "select",
                    "required": bool(q.get("required")), "section": "eeo",
                    "options": [a.get("label") or "" for a in q.get("answer_options") or []]})
    return out or None
