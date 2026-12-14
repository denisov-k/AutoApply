"""Карьерные системы работодателей (Greenhouse, Lever, Ashby, SmartRecruiters, Personio, BambooHR...): всё про одну
систему в одном модуле.

Модуль площадки задаёт:
- NAME: имя системы, как в companies.txt («greenhouse:openai»);
- HOSTS: регулярка хостов её страниц (jobs.ashbyhq.com, *.bamboohr.com);
- feed(c, slug) -> (название компании, [вакансия]): публичная выгрузка вакансий компании без ключа.
  Вакансия — словарь: id, title, location, remote, url, apply_url, posted (ISO), description, salary
  ((от, до, валюта, период) или None); необязательно needs_details (текст подгружает details) и extra (поля
  в Vacancy.extra, например job_id);
- ID (необязательно): префикс id вакансии в базе («ats:<ID>:<slug>:<id>»), по умолчанию NAME;
- details(v) (необязательно): дозагрузить текст вакансии, если выгрузка отдаёт его только по одной;
- alive(url) (необязательно): снята ли вакансия, если по ответу страницы этого не понять: True/False, None — не знаю;
- form_schema(url) (необязательно): поля формы отклика из открытых данных системы, без браузера: список словарей
  id, label, type (text, textarea, select, multiselect, checkbox, file), required, options. None — не смогла;
  тогда поля читает общий разбор страницы (aa/apply/formschema.py);
- DIRECT_FILL (необязательно): True — форму этой системы заполняет и отправляет скрипт по листу ответов
  (browser/form_fill.mjs) без модели; не справился — браузерная сессия с моделью. Ставить после проверки на живых формах;
- NOTES / CHROME_NOTES (необязательно): подсказки для заполнения формы этой системы: общие (сервер и Chrome) и только
  для Claude in Chrome. Попадают в задачу формы только для её площадки (forms_notes).

Новая система: модуль в этом пакете и строка в MODULES.
"""
from __future__ import annotations

import importlib
import re
from types import ModuleType
from urllib.parse import urlparse

MODULES = ("greenhouse", "lever", "ashby", "smartrecruiters", "workable", "recruitee", "personio", "teamtailor",
           "bamboohr")
# Системы без модуля (выгрузки без ключа нет), но это страницы работодателя: ссылку на них берём как оригинал вакансии
OTHER_HOSTS = r"myworkdayjobs\.com|breezy\.hr|jobvite\.com|icims\.com|workforcenow\.adp\.com|pinpointhq\.com|join\.com"

_cache: dict[str, ModuleType] = {}


def get(name: str) -> ModuleType | None:
    if name not in MODULES:
        return None
    if name not in _cache:
        _cache[name] = importlib.import_module(f"{__name__}.{name}")
    return _cache[name]


def all_platforms() -> list[ModuleType]:
    return [get(n) for n in MODULES]


def names() -> tuple[str, ...]:
    return MODULES


def _host(url: str) -> str:
    return (urlparse(url or "").hostname or "").lower()


def by_url(url: str) -> ModuleType | None:
    """Модуль системы, на которой открывается эта ссылка."""
    host = _host(url)
    for p in all_platforms():
        if re.search(rf"(^|\.)({p.HOSTS})$", host, re.I):
            return p
    return None


def is_employer_ats(url: str) -> bool:
    """Ссылка ведёт в карьерную систему работодателя (с модулем или без)."""
    return bool(by_url(url) or re.search(rf"(^|\.)({OTHER_HOSTS})$", _host(url), re.I))


def feed(c, name: str, slug: str) -> tuple[str, list[dict]]:
    return get(name).feed(c, slug)


def details(v):
    p = get(v.extra.get("ats") or "")
    if p is not None and hasattr(p, "details"):
        return p.details(v)
    v.extra.pop("needs_details", None)
    return v


def alive(url: str) -> bool | None:
    """Своя проверка системы, если она есть (Ashby). None — проверять по ответу страницы."""
    p = by_url(url)
    return p.alive(url) if p is not None and hasattr(p, "alive") else None


def form_schema(url: str) -> list[dict] | None:
    """Поля формы от самой системы (Greenhouse отдаёт их в API). None — у системы такой выгрузки нет."""
    p = by_url(url)
    return p.form_schema(url) if p is not None and hasattr(p, "form_schema") else None


def direct_fill(url: str) -> bool:
    """Форму на этой системе можно заполнить скриптом по листу ответов (DIRECT_FILL)."""
    p = by_url(url)
    return bool(p is not None and getattr(p, "DIRECT_FILL", False))


def forms_notes(url: str, chrome: bool = False) -> str:
    """Подсказки для формы на этой площадке: общие и, для Claude in Chrome, его собственные. "" — подсказок нет."""
    p = by_url(url)
    if p is None:
        return ""
    parts = [getattr(p, "NOTES", "")] + ([getattr(p, "CHROME_NOTES", "")] if chrome else [])
    return "\n".join(x.strip() for x in parts if x and x.strip())


def locations_note(v) -> str:
    locs = v.extra.get("locations") or []
    return f"Locations (same role posted per country): {'; '.join(locs)}\n" if len(locs) > 1 else ""


def slug_title(slug: str) -> str:
    return slug.replace("-", " ").title()
