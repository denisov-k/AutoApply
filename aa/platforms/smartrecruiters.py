"""SmartRecruiters (jobs.smartrecruiters.com)."""
from __future__ import annotations

import time

from aa.core import strip_html

NAME = "smartrecruiters"
HOSTS = r"smartrecruiters\.com"
FEED = "https://api.smartrecruiters.com/v1/companies/{}/postings"
NOTES = """Форма «Easy apply» в два шага: личные данные и резюме, затем «Preliminary questions» с согласиями.
Город — поле с подсказками: ввести город и выбрать вариант из списка. Код телефона — отдельный список: открыть,
ввести страну, выбрать. Автозаполнение из резюме поля не заполняет: вводить самим. Сервер SmartRecruiters
часто не пускает («Access is temporarily restricted»): тогда форма уходит в Chrome."""
CHROME_NOTES = """Поля и кнопки внутри shadow DOM, `file_upload` поле резюме не видит. Резюме загружать так:
(1) скриптом добавить на страницу обычное поле
`<input type=file id=aa-proxy-cv aria-label="AA proxy resume" style="position:fixed;top:0;left:0;z-index:99999">`;
(2) найти его (`find "AA proxy resume"`) и загрузить в него PDF через `file_upload`; (3) скриптом обойти
shadow root-ы, найти `input#spl-dropzone-file-input-1` (дополнительные файлы на втором шаге:
`spl-dropzone-file-input-3` и т.п.), положить файл через `DataTransfer`, вызвать `change`
(`bubbles: true, composed: true`) и удалить временное поле. Через несколько секунд под зоной загрузки появится
имя файла (проверить скриптом по тексту). Координаты полей брать скриптом (`getBoundingClientRect` у элемента,
найденного обходом shadow root-ов) или со снимка экрана."""


def feed(c, slug: str) -> tuple[str, list[dict]]:
    name, out = slug, []
    for offset in range(0, 1000, 100):   # у крупных компаний тысячи вакансий: не больше 10 страниц
        r = c.get(FEED.format(slug), params={"limit": 100, "offset": offset})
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
                        "ref": j.get("ref"), "needs_details": True, "extra": {"ref": j.get("ref")}})
        if offset + 100 >= int(d.get("totalFound") or 0):
            break
        time.sleep(0.3)
    return name, out


def details(v):
    """Текст вакансии SmartRecruiters отдаёт только по одной."""
    from aa.collectors.common import http_client
    ref = v.extra.pop("ref", None)
    v.extra.pop("needs_details", None)
    if not ref:
        return v
    with http_client() as c:
        r = c.get(ref)
        if r.status_code == 200:
            j = r.json()
            secs = ((j.get("jobAd") or {}).get("sections") or {})
            v.description = "\n\n".join(strip_html((secs.get(k) or {}).get("text") or "") for k in
                                        ("companyDescription", "jobDescription", "qualifications",
                                         "additionalInformation"))[:6000]
            if j.get("applyUrl"):
                v.extra["apply_url"] = j["applyUrl"]
    return v
