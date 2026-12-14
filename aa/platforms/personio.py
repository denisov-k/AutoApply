"""Personio (*.jobs.personio.de / .com)."""
from __future__ import annotations

import xml.etree.ElementTree as ET

from aa.texttools import strip_html
NAME = "personio"
HOSTS = r"personio\.(de|com)"
FEED = "https://{}.jobs.personio.de/xml"
NOTES = """Обычная форма на одной странице: поля заполняются через find + form_input, файлы — в «CV» и «Other».
Отдельного поля под письмо часто нет: тогда письмо файлом в «Other». Перед отправкой бывает Cloudflare
Turnstile: не обходить, форма уходит владельцу."""


def feed(c, slug: str) -> tuple[str, list[dict]]:
    r = c.get(FEED.format(slug))
    r.raise_for_status()
    root = ET.fromstring(r.content)
    name, out = slug, []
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
