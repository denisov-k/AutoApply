"""Карьерные страницы компаний: Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Recruitee, Personio, Teamtailor (companies.txt)."""
from __future__ import annotations

import html
import re
import time
from datetime import datetime, timezone
from typing import Iterator

import httpx

from ..core import ROOT, Vacancy, db, strip_html
from .common import _client, _parse_money, _recent, log


ATS_KINDS = ("greenhouse", "lever", "ashby", "smartrecruiters", "workable", "recruitee", "personio", "teamtailor")


ATS_LINE = re.compile(r"^(" + "|".join(ATS_KINDS) + r"):([A-Za-z0-9_.-]+)\s*(?:#\s*(.*))?$")


def ats_companies(cfg: dict) -> list[tuple[str, str, str]]:
    """companies.txt: строки «ashby:openai  # OpenAI». Возвращает [(ats, slug, имя)]."""
    p = ROOT / cfg.get("boards", {}).get("companies_file", "companies.txt")
    if not p.exists():
        p = ROOT / "companies.example.txt"   # свой список ещё не создан: берём пример из репозитория
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = ATS_LINE.match(line)
        if m:
            name = (m.group(3) or "").split("(")[0].strip() or m.group(2).replace("-", " ").title()
            out.append((m.group(1), m.group(2), name))
    return out


def _ms_iso(ms) -> str:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).isoformat()
    except (TypeError, ValueError):
        return ""


# У крупных компаний сотни вакансий, и \bai\b ловит «Account Executive, AI Native». По умолчанию берём только
# инженерные роли и роли руководителей разработки, без инфраструктуры, железа и research.
# Для другой профессии переопределите в [filters]: ats_role_include / ats_role_exclude ("" = не фильтровать).
ATS_ENG = (r"engineer|developer|\bdev\b|architect|\bcto\b|head of (engineering|development|ai|platform|product engineering)|"
                     r"tech(nical)? lead|team lead|engineering (manager|lead)|founding")


ATS_EXCLUDE = (r"infrastructure|reliability|kernel|compiler|hardware|silicon|datacenter|data center|network|"
                         r"firmware|embedded|research|scientist|security|solutions? (engineer|architect)|delivery|specialist|applied ai architect|consult|sales engineer|support engineer|"
                         r"forward.?deployed|deployment strategist|customer|\bios\b|android|mobile|data engineer|analytics engineer|"
                         r"\bml (engineer|infra|research|platform)|mlops|machine learning (engineer|research|infra)|\binfra\b|"
                         r"performance|gpu|inference|training|\bsre\b|devops|site reliability|operations engineer|"
                         r"developer relations|devrel|developer advocate|"
                         r"\bjava\b|golang|\bgo\b|rust|scala|c\+\+|\.net|intern|new grad|junior|recruit|"
                         r"account manager|cloud operator")


class AtsTitle:
    """Фильтр названий для карьерных страниц: title_include/exclude из конфига
    + ats_role_include/ats_role_exclude (по умолчанию ATS_ENG/ATS_EXCLUDE)."""

    def __init__(self, cfg: dict, title_re: str | None = None):
        f = cfg["filters"]
        self.inc = re.compile(title_re or f.get("title_include") or ".", re.I)
        self.exc = re.compile(f["title_exclude"], re.I) if f.get("title_exclude") else None   # пустая регулярка = всё
        eng, ex = f.get("ats_role_include"), f.get("ats_role_exclude")
        eng = ATS_ENG if eng is None else eng
        ex = ATS_EXCLUDE if ex is None else ex
        self.eng = re.compile(eng, re.I) if eng else None
        self.ex2 = re.compile(ex, re.I) if ex else None

    def search(self, t: str) -> bool:
        return bool(self.inc.search(t) and not (self.exc and self.exc.search(t))
                    and (self.eng is None or self.eng.search(t))
                    and (self.ex2 is None or not self.ex2.search(t)))


def ats_title_key(company: str, title: str) -> str:
    """Ключ для склейки одной вакансии, опубликованной по разным странам:
    «Senior Cloud Engineer - Product Metrics (EMEA Remote)» = «Senior Cloud Engineer - Product Metrics»."""
    # убираем только скобки с регионом: «(EMEA Remote)», «(US-East)»; «(Backend)» и «(Typescript)» оставляем
    t = re.sub(r"\([^)]*\b(remote|emea|amer|namer|apac|latam|us|usa|uk|eu|europe|hybrid|onsite|on-site|east|west|"
               r"anywhere|global|americas|canada|india|germany|london|singapore)\b[^)]*\)", " ", title.lower())
    t = re.sub(r"[^0-9a-z]+", " ", t).strip()
    return f"{company.lower()}|{t}"


def _locations_note(v: Vacancy) -> str:
    locs = v.extra.get("locations") or []
    return f"Locations (same role posted per country): {'; '.join(locs)}\n" if len(locs) > 1 else ""


NEW_PER_COMPANY = 10   # крупная компания не забивает оценку одним сбором (scripts/discover_companies.py: PER_COMPANY)


def ats(cfg: dict, days: int, title_re: str) -> Iterator[Vacancy]:
    """Вакансии с карьерных страниц; одинаковые вакансии одной компании по разным странам склеиваются в одну.
    Представитель группы: вакансия с наименьшим id, чтобы от прогона к прогону он не менялся."""
    from .. import geo
    where = geo.targets(cfg)   # профиль «только эти страны»: вакансии из других стран не оцениваем
    groups: dict[str, list[Vacancy]] = {}
    for v in _ats_raw(cfg, days, title_re):
        if not geo.location_ok(v.location, v.remote, where):
            continue
        groups.setdefault(ats_title_key(v.company, v.title), []).append(v)
    con = db()
    fresh: dict[str, int] = {}
    for vs in groups.values():
        vs.sort(key=lambda x: x.id)
        new = not con.execute("SELECT 1 FROM vacancies WHERE id=?", (vs[0].id,)).fetchone()
        co = f"{vs[0].extra.get('ats')}:{vs[0].extra.get('slug')}"
        if new:   # не больше NEW_PER_COMPANY новых вакансий одной компании за сбор, остальные в следующий раз
            fresh[co] = fresh.get(co, 0) + 1
            if fresh[co] > NEW_PER_COMPANY:
                continue
        v = vs[0]
        locs = []
        for x in vs:
            if x.location and x.location not in locs:
                locs.append(x.location)
        v.extra["locations"] = locs
        if len(vs) > 1:
            v.extra["also_ids"] = [x.id for x in vs[1:]]
            v.remote = any(x.remote for x in vs)
            v.location = "; ".join(locs)[:300]
            v.description = (_locations_note(v) + v.description)[:6000]
        yield v


def _ats_raw(cfg: dict, days: int, title_re: str) -> Iterator[Vacancy]:
    rx = AtsTitle(cfg, title_re)
    with _client() as c:
        for kind, slug, name in ats_companies(cfg):
            try:
                if kind == "greenhouse":
                    r = c.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
                    r.raise_for_status()
                    for j in r.json().get("jobs", []):
                        if not rx.search(j.get("title") or "") or not _recent(j.get("updated_at"), days):
                            continue
                        loc = (j.get("location") or {}).get("name") or ""
                        yield Vacancy(
                            id=f"ats:gh:{slug}:{j['id']}", source="ats", url=j.get("absolute_url") or "",
                            title=j.get("title", ""), company=name, location=loc,
                            remote=bool(re.search(r"remote|anywhere", loc, re.I)), posted_at=j.get("updated_at") or "",
                            extra={"ats": kind, "slug": slug, "job_id": j["id"], "apply_url": j.get("absolute_url"), "needs_details": True},
                        )
                elif kind == "lever":
                    r = c.get(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"})
                    r.raise_for_status()
                    for j in r.json():
                        ts = _ms_iso(j.get("createdAt"))
                        if not rx.search(j.get("text") or "") or not _recent(ts, days):
                            continue
                        cat = j.get("categories") or {}
                        loc = cat.get("location") or ", ".join(cat.get("allLocations") or [])
                        desc = (j.get("descriptionPlain") or "") + "\n" + "\n".join(
                            f"{x.get('text')}:\n{strip_html(x.get('content'))}" for x in (j.get("lists") or []))
                        sal = j.get("salaryRange") or {}
                        yield Vacancy(
                            id=f"ats:lever:{slug}:{j['id']}", source="ats", url=j.get("hostedUrl") or "",
                            title=j.get("text", ""), company=name, location=loc,
                            salary_from=sal.get("min"), salary_to=sal.get("max"), currency=sal.get("currency"),
                            salary_period={"per-year-salary": "year", "per-month-salary": "month", "per-hour-wage": "hour"}.get(sal.get("interval"), "year"),
                            remote=(j.get("workplaceType") == "remote") or bool(re.search(r"remote", loc, re.I)),
                            description=desc[:6000], posted_at=ts,
                            extra={"ats": kind, "slug": slug, "apply_url": j.get("applyUrl") or j.get("hostedUrl")},
                        )
                elif kind == "ashby":
                    r = c.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}", params={"includeCompensation": "true"})
                    r.raise_for_status()
                    for j in r.json().get("jobs", []):
                        if not j.get("isListed", True) or not rx.search(j.get("title") or "") or not _recent(j.get("publishedAt"), days):
                            continue
                        locs = [j.get("location") or ""] + [x.get("location", "") for x in (j.get("secondaryLocations") or [])]
                        loc = ", ".join(x for x in locs if x)
                        comp = (j.get("compensation") or {}).get("compensationTierSummary") or ""
                        lo, hi, cur, period = _parse_money(comp)
                        desc = (j.get("descriptionPlain") or strip_html(j.get("descriptionHtml")))
                        if comp:
                            desc += f"\nCompensation: {comp}"
                        yield Vacancy(
                            id=f"ats:ashby:{slug}:{j.get('id')}", source="ats", url=j.get("jobUrl") or "",
                            title=j.get("title", ""), company=name, location=loc,
                            salary_from=lo, salary_to=hi, currency=cur, salary_period=period,
                            remote=bool(j.get("isRemote")) or j.get("workplaceType") == "Remote",
                            description=desc[:6000], posted_at=j.get("publishedAt") or "",
                            extra={"ats": kind, "slug": slug, "apply_url": j.get("applyUrl") or j.get("jobUrl")},
                        )
                elif kind in ATS_FEED:
                    company, jobs = ats_feed(c, kind, slug)
                    for j in jobs:
                        if not rx.search(j["title"]) or not _recent(j["posted"], days):
                            continue
                        lo, hi, cur, per = j["salary"] or (None, None, None, "month")
                        extra = {"ats": kind, "slug": slug, "apply_url": j["apply_url"]}
                        if j.get("needs_details"):
                            extra.update(needs_details=True, ref=j.get("ref"))
                        yield Vacancy(
                            id=f"ats:{kind}:{slug}:{j['id']}", source="ats", url=j["url"], title=j["title"],
                            company=name if name != slug.replace("-", " ").title() else company,
                            location=j["location"], remote=j["remote"], salary_from=lo, salary_to=hi,
                            currency=cur, salary_period=per, description=j["description"][:6000],
                            posted_at=j["posted"], extra=extra)
            except Exception as e:  # noqa: BLE001
                log.warning("ats %s:%s: %s", kind, slug, e)
            time.sleep(0.5)


# Ещё пять систем найма: публичные выгрузки вакансий компании без ключа (проверено 11.12.2026).
# Отклик везде через форму на сайте системы, такие формы бот заполняет (aa/webforms.py).
ATS_FEED = {
    "smartrecruiters": "https://api.smartrecruiters.com/v1/companies/{}/postings",
    "workable": "https://apply.workable.com/api/v1/widget/accounts/{}?details=true",
    # С 10.02.2027 Recruitee требует ключ работодателя для /api/offers/ (XML-выгрузка без ключа, но её адрес
    # работодатель настраивает под каждую площадку, общего адреса нет). После этой даты ответ 401: см. log.
    "recruitee": "https://{}.recruitee.com/api/offers/",
    "personio": "https://{}.jobs.personio.de/xml",
    "teamtailor": "https://{}.teamtailor.com/jobs.rss",
}


def _rfc822(s: str) -> str:
    from email.utils import parsedate_to_datetime
    try:
        return parsedate_to_datetime(s).isoformat()
    except (TypeError, ValueError):
        return ""


def ats_feed(c: httpx.Client, kind: str, slug: str) -> tuple[str, list[dict]]:
    """Вакансии компании в одном виде: (название компании, [{id, title, location, remote, url, apply_url,
    posted, description, salary, needs_details}]). Для discover_companies и сбора."""
    import xml.etree.ElementTree as ET
    url = ATS_FEED[kind].format(slug)
    out: list[dict] = []
    if kind == "smartrecruiters":
        name = slug
        for offset in range(0, 1000, 100):   # у крупных компаний тысячи вакансий: не больше 10 страниц
            r = c.get(url, params={"limit": 100, "offset": offset})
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
                            "ref": j.get("ref"), "needs_details": True})
            if offset + 100 >= int(d.get("totalFound") or 0):
                break
            time.sleep(0.3)
        return name, out
    r = c.get(url)
    if r.status_code == 401 and kind == "recruitee":
        raise RuntimeError("Recruitee требует ключ работодателя (с 10.02.2027 без ключа не отдаёт вакансии)")
    r.raise_for_status()
    if kind == "workable":
        d = r.json()
        for j in d.get("jobs") or []:
            loc = ", ".join(x for x in (j.get("city"), j.get("country")) if x)
            out.append({"id": j.get("shortcode"), "title": j.get("title") or "", "location": loc,
                        "remote": bool(j.get("telecommuting")), "url": j.get("url") or "",
                        "apply_url": j.get("application_url") or j.get("url") or "",
                        "posted": j.get("published_on") or j.get("created_at") or "",
                        "description": strip_html(j.get("description") or ""), "salary": None})
        return d.get("name") or slug, out
    if kind == "recruitee":
        d = r.json()
        name = slug
        for j in d.get("offers") or []:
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
    if kind == "personio":
        root = ET.fromstring(r.content)
        name = slug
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
    if kind == "teamtailor":
        root = ET.fromstring(r.content)
        ch = root.find("channel")
        name = slug
        for it in ch.findall("item") if ch is not None else []:
            vals = {c2.tag.split("}")[-1]: (c2.text or "").strip() for c2 in it}
            name = vals.get("company_name") or name
            locs = [" ".join((x.text or "").strip() for x in loc.iter() if x is not loc and (x.text or "").strip())
                    for loc in it.iter() if loc.tag.split("}")[-1] == "location"]
            out.append({"id": vals.get("guid") or vals.get("link"), "title": vals.get("title") or "",
                        "location": "; ".join(x for x in locs if x), "remote": vals.get("remoteStatus") in ("fully", "temporary"),
                        "url": vals.get("link") or "", "apply_url": vals.get("link") or "",
                        "posted": _rfc822(vals.get("pubDate") or ""), "description": strip_html(vals.get("description") or ""),
                        "salary": None})
        return name, out
    return slug, out


def sr_details(v: Vacancy) -> Vacancy:
    """SmartRecruiters отдаёт текст вакансии только по одной."""
    ref = v.extra.pop("ref", None)
    v.extra.pop("needs_details", None)
    if not ref:
        return v
    with _client() as c:
        r = c.get(ref)
        if r.status_code == 200:
            j = r.json()
            secs = ((j.get("jobAd") or {}).get("sections") or {})
            text = "\n\n".join(strip_html((secs.get(k) or {}).get("text") or "")
                                for k in ("companyDescription", "jobDescription", "qualifications", "additionalInformation"))
            v.description = text[:6000]
            if j.get("applyUrl"):
                v.extra["apply_url"] = j["applyUrl"]
    return v


def ats_details(v: Vacancy) -> Vacancy:
    """Greenhouse отдаёт описание только по одной вакансии."""
    e = v.extra
    if e.get("ats") == "smartrecruiters":
        return sr_details(v)
    if e.get("ats") == "greenhouse":
        with _client() as c:
            r = c.get(f"https://boards-api.greenhouse.io/v1/boards/{e['slug']}/jobs/{e['job_id']}", params={"pay_transparency": "true"})
            if r.status_code == 200:
                j = r.json()
                v.description = (_locations_note(v) + strip_html(html.unescape(j.get("content") or "")))[:6000]
                for pr in j.get("pay_input_ranges") or []:
                    if pr.get("min_cents"):
                        v.salary_from, v.salary_to = pr["min_cents"] / 100, (pr.get("max_cents") or 0) / 100 or None
                        v.currency, v.salary_period = pr.get("currency_type") or "USD", "year"
                        break
    e.pop("needs_details", None)
    return v
