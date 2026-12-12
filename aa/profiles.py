"""Профили поиска: несколько наборов «кто я и что ищу» на одном сервере, переключение в боте (/profiles).

Профиль = файлы criteria.md, facts.md, tone.md, search.toml (настройки поиска, которые составляет анкета
/profile: запросы, фильтры по названию, страны) и свои списки channels.txt и companies.txt (Telegram-каналы и
компании для сайтов, их подбирают scripts/discover_channels.py и discover_companies.py под этот профиль). Рабочие файлы лежат в profile/, копии профилей в
profile/profiles/<имя>/. Переключение: текущие файлы сохраняются в свой профиль, файлы выбранного профиля
копируются в profile/. Файла нет в профиле (например, search.toml у профиля, настроенного вручную через
config.toml): он убирается и из profile/, тогда действуют настройки config.toml.
Резюме PDF, answers.md и база вакансий общие для всех профилей.
"""
from __future__ import annotations

import json
import re
import shutil

from .core import PROFILE, db, kv_get, kv_set

FILES = ("criteria.md", "facts.md", "tone.md", "search.toml", "channels.txt", "companies.txt")
LISTS = {"channels.txt": "# Telegram-каналы с вакансиями этого профиля, по одному на строку. Подбирает\n"
                         "# scripts/discover_channels.py (раз в неделю и кнопкой после анкеты /profile).\n",
         "companies.txt": "# Компании этого профиля: <система>:<slug>  # Название. Подбирает scripts/discover_companies.py\n"
                          "# (раз в неделю и кнопкой после анкеты /profile). Системы: greenhouse, lever, ashby,\n"
                          "# smartrecruiters, workable, recruitee, personio, teamtailor.\n"}
STORE = PROFILE / "profiles"
DEFAULT = "основной"
NAME = re.compile(r"^[\w .-]{1,20}$")   # имя попадает в кнопку Telegram: не больше 64 байт


def active(con=None) -> str:
    return kv_get(con or db(), "profile_active", "") or DEFAULT


def names() -> list[str]:
    out = sorted(p.name for p in STORE.iterdir() if p.is_dir()) if STORE.exists() else []
    return out


def save_active(con=None) -> None:
    """Текущие рабочие файлы в копию активного профиля."""
    d = STORE / active(con)
    d.mkdir(parents=True, exist_ok=True)
    for f in FILES:
        src, dst = PROFILE / f, d / f
        if src.exists():
            shutil.copy2(src, dst)
        elif dst.exists():
            dst.unlink()


def switch(name: str, con=None) -> str:
    con = con or db()
    if name == active(con):
        return f"профиль «{name}» уже активен"
    d = STORE / name
    if not d.is_dir():
        return f"профиля «{name}» нет"
    save_active(con)
    for f in FILES:
        src, dst = d / f, PROFILE / f
        if src.exists():
            shutil.copy2(src, dst)
        elif dst.exists():
            dst.unlink()
    kv_set(con, "profile_active", name)
    return ""


def create(name: str, con=None) -> str:
    """Новый профиль на основе текущего (факты и стиль писем те же), дальше анкета /profile его перепишет."""
    con = con or db()
    name = name.strip()
    if not NAME.match(name):
        return "Название: до 20 букв, цифр, пробелов, точек и дефисов."
    if (STORE / name).exists():
        return f"Профиль «{name}» уже есть."
    save_active(con)
    kv_set(con, "profile_active", name)
    save_active(con)
    return ""


def write_search(search: dict, countries: list[str]) -> None:
    """profile/search.toml: настройки поиска профиля поверх config.toml (aa/core.py, load_config)."""
    q = lambda xs: "[" + ", ".join(json.dumps(x, ensure_ascii=False) for x in xs) + "]"   # noqa: E731
    s = lambda x: json.dumps(x or "", ensure_ascii=False)   # noqa: E731
    ru = [x for x in search.get("queries_ru") or [] if isinstance(x, str)][:10]
    intl = [x for x in search.get("queries") or [] if isinstance(x, str)][:8]
    inc, exc = search.get("title_include") or ".", search.get("title_exclude") or ""
    text = (
        "# Настройки поиска этого профиля. Составлены анкетой /profile, действуют поверх config.toml.\n"
        "# Править можно вручную или заново через /profile.\n\n"
        f"[filters]\ntitle_include = {s(inc)}\ntitle_exclude = {s(exc)}\n"
        f"ats_role_include = {s(inc)}   # сайты компаний и Arbeitnow: тот же фильтр\nats_role_exclude = {s(exc)}\n\n"
        f"[hh]\nqueries = {q(ru)}\nkz_queries = {q(ru if 'KZ' in countries else [])}\n\n"
        f"[boards]\nru_queries = {q(ru)}\nadzuna_queries = {q(intl)}\n\n"
        f"[salary]\ncountries = {q(countries)}\nqueries = {q(intl)}\n\n"
        f"[telegram]\nfit_regex = {s(inc)}\nchannels_file = \"profile/channels.txt\"   # свои каналы у профиля\n"
    )
    text = text.replace("adzuna_queries = ", 'companies_file = "profile/companies.txt"   # свои компании у профиля\nadzuna_queries = ', 1)
    (PROFILE / "search.toml").write_text(text, encoding="utf-8")
    for name, header in LISTS.items():   # пустые списки: их заполнит подбор под этот профиль
        p = PROFILE / name
        if not p.exists():
            p.write_text(header, encoding="utf-8")


def discover_in_background() -> None:
    """Подобрать каналы и компании под активный профиль сейчас (отчёты придут в бот)."""
    import subprocess
    import sys
    from .core import ROOT
    for script in ("discover_channels.py", "discover_companies.py"):
        subprocess.Popen([sys.executable, str(ROOT / "scripts" / script)], cwd=ROOT,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
