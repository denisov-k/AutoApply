"""Recruitee (*.recruitee.com)."""
from __future__ import annotations

from aa.texttools import strip_html
NAME = "recruitee"
HOSTS = r"recruitee\.com"
# С 10.02.2027 Recruitee требует ключ работодателя для /api/offers/ (XML-выгрузка без ключа, но её адрес
# работодатель настраивает под каждую площадку, общего адреса нет). После этой даты ответ 401.
FEED = "https://{}.recruitee.com/api/offers/"


def feed(c, slug: str) -> tuple[str, list[dict]]:
    r = c.get(FEED.format(slug))
    if r.status_code == 401:
        raise RuntimeError("Recruitee требует ключ работодателя (с 10.02.2027 без ключа не отдаёт вакансии)")
    r.raise_for_status()
    name, out = slug, []
    for j in r.json().get("offers") or []:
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
