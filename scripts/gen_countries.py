"""Собрать data/countries.json: названия стран на основных языках (Unicode CLDR через Babel) и регионы США,
Канады и Австралии. Нужен один раз при обновлении данных: pip install babel pycountry && python scripts/gen_countries.py
Названия, которые встречаются у нескольких стран (Georgia: страна и штат США), выбрасываются: по ним страну не понять.
"""
import json
import re
from collections import defaultdict
from pathlib import Path

import pycountry
from babel import Locale

LOCALES = ["en", "de", "fr", "es", "it", "nl", "pt", "pl", "ru", "uk", "cs", "sk", "sv", "da", "nb", "fi", "ro", "hu",
           "tr", "el", "lt", "lv", "et", "bg", "hr", "sl", "sr", "ka", "kk"]
SUBDIVISIONS = ["US", "CA", "AU"]          # штаты и провинции часто пишут без страны: «Columbus, Ohio»
ALIASES = {"US": ["usa", "u.s.", "u.s.a.", "united states of america", "сша"], "GB": ["uk", "great britain", "england",
           "scotland", "wales", "northern ireland", "великобритания"], "AE": ["uae"], "NL": ["holland", "голландия"],
           "KR": ["south korea"], "CZ": ["czechia"], "RU": ["russia"]}

names: dict[str, set[str]] = defaultdict(set)
for c in pycountry.countries:
    for attr in ("name", "official_name", "common_name"):
        if getattr(c, attr, None):
            names[c.alpha_2].add(getattr(c, attr))
for loc in LOCALES:
    terr = Locale.parse(loc).territories
    for c in pycountry.countries:
        if terr.get(c.alpha_2):
            names[c.alpha_2].add(terr[c.alpha_2])
for cc in SUBDIVISIONS:
    for s in pycountry.subdivisions.get(country_code=cc):
        names[cc].add(re.sub(r"\s*\(.*?\)", "", s.name))
for cc, al in ALIASES.items():
    names[cc].update(al)

owner: dict[str, set[str]] = defaultdict(set)
for cc, ns in names.items():
    for n in ns:
        n = n.strip().lower()
        if len(n) >= 4 or n in ("usa", "uk", "uae", "сша", "oman", "chad", "peru", "cuba", "fiji", "iran", "iraq", "laos", "mali", "togo"):
            owner[n].add(cc)
out: dict[str, list[str]] = defaultdict(list)
for n, ccs in owner.items():
    if len(ccs) == 1:
        out[next(iter(ccs))].append(n)
codes = {"US": sorted(s.code.split("-")[1] for s in pycountry.subdivisions.get(country_code="US")),
         "CA": sorted(s.code.split("-")[1] for s in pycountry.subdivisions.get(country_code="CA")),
         "AU": sorted(s.code.split("-")[1] for s in pycountry.subdivisions.get(country_code="AU"))}
data = {"names": {k: sorted(v) for k, v in sorted(out.items())}, "region_codes": codes,
        "iso": sorted(c.alpha_2 for c in pycountry.countries)}
p = Path(__file__).resolve().parents[1] / "data" / "countries.json"
p.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
print(p, sum(len(v) for v in out.values()), "названий")
