"""Карьерные страницы компаний из companies.txt. Как читать каждую систему (Greenhouse, Lever, Ashby,
SmartRecruiters, Workable, Recruitee, Personio, Teamtailor, BambooHR), описано в её модуле aa/platforms/."""
from __future__ import annotations

import re
import time
from typing import Iterator

from .. import platforms
from ..core import ROOT, Vacancy, db
from .common import _client, _recent, log


ATS_KINDS = platforms.names()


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


_locations_note = platforms.locations_note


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
                mod = platforms.get(kind)
                company, jobs = mod.feed(c, slug)
                prefix = getattr(mod, "ID", kind)
                for j in jobs:
                    if not rx.search(j["title"]) or not _recent(j["posted"], days):
                        continue
                    lo, hi, cur, per = j.get("salary") or (None, None, None, "month")
                    extra = {"ats": kind, "slug": slug, "apply_url": j["apply_url"]}
                    extra.update(j.get("extra") or {})
                    if j.get("needs_details"):
                        extra["needs_details"] = True
                    yield Vacancy(
                        id=f"ats:{prefix}:{slug}:{j['id']}", source="ats", url=j["url"], title=j["title"],
                        company=name if name != platforms.slug_title(slug) else company,
                        location=j["location"], remote=j["remote"], salary_from=lo, salary_to=hi,
                        currency=cur, salary_period=per, description=(j.get("description") or "")[:6000],
                        posted_at=j["posted"], extra=extra)
            except Exception as e:  # noqa: BLE001
                log.warning("ats %s:%s: %s", kind, slug, e)
            time.sleep(0.5)


# Совместимость со старыми именами (aa/boards.py, scripts/discover_companies.py)
ATS_FEED = {n: getattr(platforms.get(n), "FEED", "") for n in platforms.names() if getattr(platforms.get(n), "FEED", "")}


def ats_feed(c, kind: str, slug: str) -> tuple[str, list[dict]]:
    """Вакансии компании в одном виде: см. aa/platforms/__init__.py."""
    return platforms.feed(c, kind, slug)


def ats_details(v: Vacancy) -> Vacancy:
    """Дозагрузить текст вакансии, если система отдаёт его только по одной (Greenhouse, SmartRecruiters)."""
    return platforms.details(v)


sr_details = ats_details
