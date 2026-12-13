"""Реестр источников вакансий: одно описание на источник.

Новый источник: модуль со сборщиком в aa/collectors/ и одна запись Source ниже.
Отсюда берутся: порядок сбора и список для --only (run.py), включён ли источник ([boards] в config.toml или
по стране пользователя), подгрузка деталей вакансии, название в боте, страны для автоподключения, ключ API.

collect(ctx) -> Iterator[Vacancy]; ctx: cfg, days, b ([boards] с учётом автоподключения), hh_tool.
details(v, ctx) -> Vacancy: дочитать вакансию, если у неё extra.needs_details (или всегда, для hh).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Iterator

from aa.collectors import adzuna, arbeitnow, ats, common, cryptojobslist, getmatch, habr, hn, linkedin, remote, russia, telegram
from aa.core import Vacancy


@dataclass
class Ctx:
    cfg: dict
    days: int
    b: dict
    hh_tool: object = None


@dataclass
class Source:
    name: str                                   # как в базе (vacancies.source) и в --only
    title: str                                  # как видит пользователь
    collect: Callable[[Ctx], Iterator[Vacancy]] | None = None   # None: вакансии приходят иначе (рассылки из почты)
    details: Callable[[Vacancy, Ctx], Vacancy] | None = None
    flag: str | None = None                     # ключ в [boards]; по умолчанию name
    countries: tuple[str, ...] = ()             # для этих стран включается сам (aa/collectors/by_country.py)
    key: str | None = None                      # нужен ключ API: имя в aa/keys.py (или "adzuna")
    always: bool = False                        # включён всегда (hh, Telegram при наличии каналов)
    enabled_if: Callable[[Ctx], bool] | None = None
    details_always: bool = False                # details для каждой вакансии, а не только needs_details
    filters_inside: bool = False                # сборщик сам отсеивает по ролям: 0 вакансий не значит поломку
    extra: dict = field(default_factory=dict)


def _hh_collect(ctx: Ctx):
    from aa.apply import hh
    return (hh.to_vacancy(it) for it in hh.search(ctx.hh_tool, ctx.cfg))


def _hh_details(v: Vacancy, ctx: Ctx) -> Vacancy:
    if ctx.hh_tool is None:
        return v
    from aa.apply import hh
    return hh.enrich(ctx.hh_tool, v)


def _adzuna_on(ctx: Ctx) -> bool:
    """Adzuna: явный флаг [boards] adzuna, иначе включён сам, если есть ключ и у профиля страны, где Adzuna работает."""
    if "adzuna" in ctx.b:
        return bool(ctx.b["adzuna"])
    from aa.scoring.salary import ADZUNA, _adzuna_key, targets
    countries = ctx.b.get("adzuna_countries") or targets(ctx.cfg)
    return bool(_adzuna_key()) and any(str(c).upper() in ADZUNA for c in countries)


SOURCES: list[Source] = [
    Source("hh", "hh.ru", _hh_collect, _hh_details, details_always=True,
           enabled_if=lambda c: bool(c.cfg.get("hh", {}).get("queries") or c.cfg.get("hh", {}).get("kz_queries"))),
    Source("remotive", "Remotive", lambda c: remote.remotive(c.days, c.b.get("remotive_category"))),
    Source("remoteok", "RemoteOK", lambda c: remote.remoteok(c.days)),
    Source("wwr", "WeWorkRemotely", lambda c: remote.weworkremotely(c.days, c.b.get("weworkremotely_feeds")),
           flag="weworkremotely"),
    Source("himalayas", "Himalayas", lambda c: remote.himalayas(c.days)),
    Source("habr", "Хабр Карьера", lambda c: habr.habr(c.b.get("habr_queries", []), c.days),
           lambda v, c: habr.habr_details(v)),
    Source("linkedin", "LinkedIn", lambda c: linkedin.linkedin(c.b.get("linkedin_queries", []), min(c.days, 2)),
           lambda v, c: linkedin.linkedin_details(v)),
    Source("hn", "Hacker News", lambda c: hn.hn_hiring(c.days)),
    Source("getmatch", "getmatch", lambda c: getmatch.getmatch(max(c.days, 7))),
    Source("cryptojobslist", "CryptoJobsList", lambda c: cryptojobslist.cryptojobslist(c.days),
           lambda v, c: cryptojobslist.cryptojobslist_details(v)),
    Source("ats", "сайт компании", lambda c: ats.ats(c.cfg, max(c.days, 14), c.cfg["filters"]["title_include"]),
           lambda v, c: ats.ats_details(v), filters_inside=True),
    Source("adzuna", "Adzuna", lambda c: adzuna.adzuna(c.cfg, max(c.days, 3)), lambda v, c: common.click_details(v),
           key="adzuna", enabled_if=lambda c: _adzuna_on(c)),
    Source("arbeitnow", "Arbeitnow", lambda c: arbeitnow.arbeitnow(c.cfg, c.days, bool(c.b.get("arbeitnow_visa"))),
           countries=("DE", "AT", "CH"), filters_inside=True),
    Source("superjob", "SuperJob", lambda c: russia.superjob(c.cfg, c.days), countries=("RU",), key="superjob"),
    Source("trudvsem", "Работа России", lambda c: russia.trudvsem(c.cfg, c.days), countries=("RU",)),
    Source("tg", "Telegram",
           lambda c: telegram.telegram(telegram.tg_channels(c.cfg), c.cfg["telegram"].get("lookback_days", c.days),
                                     c.cfg["telegram"]["max_posts_per_channel"]),
           lambda v, c: telegram.tg_details(v), enabled_if=lambda c: bool(telegram.tg_channels(c.cfg))),
    Source("alert", "рассылка вакансий", None, lambda v, c: common.click_details(v)),
    Source("link", "по ссылке", None),   # вакансии, которые прислал владелец (aa/apply/linkadd.py)   # вакансии из почты (aa/apply/inbox.py)
]
BY_NAME = {s.name: s for s in SOURCES}
NAMES = [s.name for s in SOURCES if s.collect]          # порядок сбора, run.py --only
TITLES = {s.name: s.title for s in SOURCES}


def get(name: str) -> Source | None:
    return BY_NAME.get(name)


def enabled(s: Source, ctx: Ctx) -> bool:
    if s.enabled_if:
        return s.enabled_if(ctx)
    if s.always:
        return True
    return bool(ctx.b.get(s.flag or s.name))


def has_key(s: Source) -> bool:
    """Есть ли ключ, если источнику он нужен. Без ключа источник сам просит его и отдаёт 0 вакансий."""
    if not s.key:
        return True
    if s.key == "adzuna":
        from aa.scoring.salary import _adzuna_key
        return bool(_adzuna_key())
    from aa import keys
    return bool(keys.get(s.key))


def details(v: Vacancy, ctx: Ctx) -> Vacancy:
    s = BY_NAME.get(v.source)
    if s and s.details and (s.details_always or v.extra.get("needs_details")):
        return s.details(v, ctx)
    return v
