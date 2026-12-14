"""Arbeitnow: Германия и ЕС, бесплатный публичный API."""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Iterator

import httpx

from aa.core import Vacancy

from aa.texttools import strip_html
from aa.collectors.ats import AtsTitle
from aa import geo


def arbeitnow(cfg: dict, days: int, visa: bool = False) -> Iterator[Vacancy]:
    """Arbeitnow: Германия и ЕС, любые профессии, бесплатный публичный API без ключа (около 300 вакансий в сутки).
    Условия: не злоупотреблять, ссылка на сайт желательна; для коммерческого использования автор просит
    договориться об оплате (README, «Условия источников»). Лента общая на все профессии, поэтому роль
    фильтруется так же строго, как у сайтов компаний: ats_role_include / ats_role_exclude (AtsTitle)."""
    since = time.time() - days * 86400
    role = AtsTitle(cfg)
    where = geo.targets(cfg)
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
                if not geo.location_ok(j.get("location") or "", bool(j.get("remote")), where):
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
