"""Совместимость: сборщики переехали в пакет aa/collectors/ (по файлу на источник или семейство).
Описание источников: aa/registry.py. Старые импорты вида `from aa import boards; boards.trudvsem(...)` работают."""
from __future__ import annotations

from .collectors.common import log, UA, _client, _recent, _parse_money, _clean_url, page_text, PLATFORM_RE, platform_of, click_details
from .collectors.remote import REMOTIVE_CATEGORY, remotive, remoteok, WWR_FEEDS, weworkremotely, himalayas
from .collectors.habr import habr, habr_details
from .collectors.linkedin import linkedin, linkedin_details
from .collectors.telegram import tg_channels, CONTACT_RE, _tg_pages, telegram, TG_APPLY_RE, TG_SKIP_HOSTS, TG_NOT_TITLE, TG_SHORT_POST, _tg_links, TG_POST_RE, TG_OPEN_RE, TG_DIGEST_HEAD, _tg_reposts, tg_post, tg_parse_post, tg_details
from .collectors.adzuna import adzuna
from .collectors.arbeitnow import arbeitnow
from .collectors.russia import _queries_ru, trudvsem, superjob
from .collectors.hn import hn_hiring
from .collectors.getmatch import getmatch
from .collectors.cryptojobslist import cryptojobslist, cryptojobslist_details
from .collectors.ats import ATS_KINDS, ATS_LINE, ats_companies, _ms_iso, ATS_ENG, ATS_EXCLUDE, AtsTitle, ats_title_key, _locations_note, ats, _ats_raw, ATS_FEED, _rfc822, ats_feed, sr_details, ats_details

__all__ = [
    "log",
    "UA",
    "_client",
    "_recent",
    "_parse_money",
    "_clean_url",
    "page_text",
    "PLATFORM_RE",
    "platform_of",
    "click_details",
    "REMOTIVE_CATEGORY",
    "remotive",
    "remoteok",
    "WWR_FEEDS",
    "weworkremotely",
    "himalayas",
    "habr",
    "habr_details",
    "linkedin",
    "linkedin_details",
    "tg_channels",
    "CONTACT_RE",
    "_tg_pages",
    "telegram",
    "TG_APPLY_RE",
    "TG_SKIP_HOSTS",
    "TG_NOT_TITLE",
    "TG_SHORT_POST",
    "_tg_links",
    "TG_POST_RE",
    "TG_OPEN_RE",
    "TG_DIGEST_HEAD",
    "_tg_reposts",
    "tg_post",
    "tg_parse_post",
    "tg_details",
    "adzuna",
    "arbeitnow",
    "_queries_ru",
    "trudvsem",
    "superjob",
    "hn_hiring",
    "getmatch",
    "cryptojobslist",
    "cryptojobslist_details",
    "ATS_KINDS",
    "ATS_LINE",
    "ats_companies",
    "_ms_iso",
    "ATS_ENG",
    "ATS_EXCLUDE",
    "AtsTitle",
    "ats_title_key",
    "_locations_note",
    "ats",
    "_ats_raw",
    "ATS_FEED",
    "_rfc822",
    "ats_feed",
    "sr_details",
    "ats_details",
]
