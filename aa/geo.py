"""Страна вакансии по строке места: «Venlo, Netherlands», «Columbus, OH», «Remote - EU».

Названия стран на основных языках и регионы США, Канады и Австралии лежат в data/countries.json
(собирается scripts/gen_countries.py из Unicode CLDR). Если страну понять нельзя, вакансия не отсекается:
её оценит модель. Отсекаются только вакансии, где страна названа и она не из стран поиска профиля.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache

from aa.core import ROOT
from aa.core import db, kv_get
REMOTE_RE = re.compile(r"remote|удал[её]нн|anywhere|home.?office|thuiswerk|telearbeit|télétravail|zdaln", re.I)
CODE_RE = re.compile(r"(?:^|[,(/|;–-])\s*([A-Z]{2})\s*(?=$|[,)/|;])")
CODE_ALIAS = {"UK": "GB"}


@lru_cache(maxsize=1)
def _data() -> tuple[re.Pattern, dict[str, str], dict[str, set[str]], set[str]]:
    d = json.loads((ROOT / "data" / "countries.json").read_text(encoding="utf-8"))
    owner = {n: cc for cc, ns in d["names"].items() for n in ns}
    names = sorted(owner, key=len, reverse=True)   # длинные раньше: «New Jersey» (США), а не «Jersey»
    rx = re.compile(r"(?<!\w)(" + "|".join(re.escape(n) for n in names) + r")(?!\w)", re.I)
    regions = {cc: set(codes) for cc, codes in d["region_codes"].items()}
    return rx, owner, regions, set(d["iso"])


def countries_in(location: str) -> set[str]:
    """Коды стран, названных в строке места. Двухбуквенный код может значить несколько стран
    (CA: Канада или Калифорния), тогда возвращаются все варианты."""
    if not location:
        return set()
    rx, owner, regions, iso = _data()
    out = {owner[m.group(1).lower()] for m in rx.finditer(location)}
    for m in CODE_RE.finditer(location):
        code = CODE_ALIAS.get(m.group(1), m.group(1))
        out |= {code} if code in iso else set()
        out |= {cc for cc, codes in regions.items() if m.group(1) in codes}
    return out


def location_ok(location: str, remote: bool, targets: list[str] | set[str]) -> bool:
    """Вакансия может подойти по месту: страна не названа, удалённая, или одна из названных стран есть в targets."""
    if not targets or remote or REMOTE_RE.search(location or ""):
        return True
    found = countries_in(location)
    return not found or bool(found & {t.upper() for t in targets})


def targets(cfg: dict, con=None) -> list[str]:
    """Страны, вне которых вакансии отсекаются ([filters] only_countries у профиля), иначе []."""
    if not cfg.get("filters", {}).get("only_countries"):
        return []
    return countries(cfg, con)


def countries(cfg: dict, con=None) -> list[str]:
    """Страны профиля: [salary] countries (search.toml) и /salary (kv salary_countries)."""
    con = con or db()
    out: list[str] = []
    for raw in (kv_get(con, "salary_countries", ""),):   # страны профиля приходят через search.toml ([salary] countries)
        try:
            out += json.loads(raw or "[]")
        except ValueError:
            pass
    out += cfg.get("salary", {}).get("countries", [])
    return sorted({c.upper() for c in out if isinstance(c, str) and len(c) == 2})
