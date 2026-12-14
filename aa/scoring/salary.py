"""Пороги зарплаты по странам: для каждой свой общий минимум и порог для руководящих ролей.

Страны поиска задаёт пользователь: /salary NL DE в боте или [salary] countries в config.toml. Как только страна
задана, бот собирает по ней вакансии с вилкой по вашим поисковым запросам: hh.ru для России и СНГ, Adzuna для
Великобритании, США, Европы и др. Если для Adzuna нет ключа, бот просит его в Telegram (Adzuna платный: 25 тестовых запросов, дальше подписка),
сохраняет в secrets/adzuna.json, удаляет сообщение с ключом и продолжает. Руководящие роли среди собранных
отмечает Claude. Сразу после сбора в бот приходит предложение порогов. Страна без источника ждёт, пока наберутся
вакансии из обычного поиска; до тех пор действует порог из config.toml.

Рынок вакансии из обычного поиска (страну, по меркам которой платит работодатель; для удалёнки страна компании)
и то, руководящая ли роль, определяет Claude при оценке: поля market и role_family (head/lead). У вакансий,
отсечённых до оценки, страна берётся по местной валюте (рубли: RU, тенге: KZ...).
Порог: нижняя четверть верха вилки; медиана: сколько обычно платят. Нужно от 15 вилок по стране. Когда в базе
своих вакансий страны за 120 дней больше, чем собранных, считается по ним. Проверка раз в день, сбор по странам и полный
пересчёт раз в 30 дней. «Поставить», «Оставить» или свои цифры; без ответа через 3 дня ставятся подобранные.
Пороги хранятся в kv salary_floors, ₽ в месяц. Для стран без своего порога: [salary] min_rub / min_rub_strong_role.
"""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone

from aa import rates as fx_source
from aa.core import SECRETS, db, kv_get, kv_set
from aa.i18n import tr
from aa import llm
from aa import hh
from aa import geo
from aa import texttools
from aa import prompts
log = logging.getLogger("aa.scoring.salary")
EVERY_DAYS = 30
AUTO_APPLY_DAYS = 3
MIN_SAMPLE = 15
LEAD = {"head", "lead"}
# местные валюты, по которым страну можно понять без оценки (доллары и евро платят в разных странах)
LOCAL = {"RUB": "RU", "RUR": "RU", "KZT": "KZ", "BYR": "BY", "BYN": "BY", "UZS": "UZ", "UAH": "UA", "GEL": "GE",
         "AMD": "AM", "AZN": "AZ", "KGS": "KG", "PLN": "PL", "GBP": "GB", "CHF": "CH", "SEK": "SE", "NOK": "NO",
         "DKK": "DK", "CZK": "CZ", "TRY": "TR", "INR": "IN", "CAD": "CA", "AUD": "AU", "JPY": "JP"}
MAX_MONTH_RUB = 2_500_000   # «месячная» сумма выше этого почти наверняка годовая (ошибка площадки или парсера)
_CACHE: list = [0.0, {}]
# откуда брать вакансии с вилкой по стране сразу, без накопления
HH_AREAS = {"RU": 113, "KZ": 40, "BY": 16, "UZ": 97, "AZ": 9, "GE": 28, "KG": 48, "AM": 13}
ADZUNA = {"GB": "GBP", "US": "USD", "AT": "EUR", "AU": "AUD", "BE": "EUR", "BR": "BRL", "CA": "CAD", "CH": "CHF",
          "DE": "EUR", "ES": "EUR", "FR": "EUR", "IN": "INR", "IT": "EUR", "MX": "MXN", "NL": "EUR", "NZ": "NZD",
          "PL": "PLN", "SG": "SGD", "ZA": "ZAR"}
ADZUNA_KEY = SECRETS / "adzuna.json"


def fx_rates(cfg: dict) -> dict:
    """Курсы к рублю: [salary] rates_to_rub из конфига, поверх них свежие (aa/rates.py, обновляются раз в день)."""
    return fx_source.merge(cfg.get("salary", {}).get("rates_to_rub") or {})


def monthly_rub(top, currency, period, rates: dict) -> float | None:
    """Верх вилки в ₽ в месяц. None, если суммы или курса нет."""
    rate = rates.get((currency or "").upper())
    if not top or rate is None:
        return None
    amount = float(top)
    if period == "year":
        amount /= 12
    elif period == "hour":
        amount *= 160
    elif amount * rate > MAX_MONTH_RUB:
        amount /= 12
    return amount * rate


def market_of(brain: dict | None, currency: str | None) -> str | None:
    m = ((brain or {}).get("market") or "").strip().upper()
    if re.fullmatch(r"[A-Z]{2}", m):
        return m
    return LOCAL.get((currency or "").upper())


def saved_floors(con) -> dict:
    try:
        return json.loads(kv_get(con, "salary_floors", "") or "{}")
    except ValueError:
        return {}


def floors(cfg: dict, market: str | None = None, con=None) -> tuple[int, int]:
    """(общий минимум, минимум для руководящих ролей) для рынка, ₽ в месяц."""
    if time.time() - _CACHE[0] > 60 or con is not None:
        _CACHE[:] = [time.time(), saved_floors(con or db())]
    s = cfg.get("salary", {})
    base = int(s.get("min_rub", 0) or 0)
    strong = int(s.get("min_rub_strong_role", base) or base)
    f = _CACHE[1].get(market or "") or {}
    return int(f.get("base") or base), int(f.get("strong") or f.get("base") or strong)


def all_floors(cfg: dict) -> dict:
    floors(cfg)
    return dict(_CACHE[1])


def _round(v: float) -> int:
    step = 10000 if v >= 100000 else 1000
    return int(round(v / step) * step)


def market(cfg: dict, con=None) -> dict:
    """{страна: {'base', 'strong', 'median', 'median_strong', 'n', 'n_strong'}} по рынку, ₽ в месяц."""
    con = con or db()
    rates = fx_rates(cfg)
    since = (datetime.now(timezone.utc) - timedelta(days=120)).isoformat()
    groups: dict[str, tuple[list, list]] = {}
    for r in con.execute("SELECT salary_from, salary_to, currency, salary_period, brain FROM vacancies "
                         "WHERE found_at>? AND (salary_to IS NOT NULL OR salary_from IS NOT NULL) "
                         "AND (score>=55 OR status_reason LIKE 'вилка ниже порога%')", (since,)):
        rub = monthly_rub(r["salary_to"] or r["salary_from"], r["currency"], r["salary_period"], rates)
        brain = json.loads(r["brain"] or "{}")
        mk = market_of(brain, r["currency"])
        if not rub or not mk:
            continue
        allv, strong = groups.setdefault(mk, ([], []))
        allv.append(rub)
        if (brain.get("role_family") or "").lower() in LEAD:
            strong.append(rub)

    snaps = snapshots(con)
    src = {mk: tr("вакансии из поиска") for mk in groups}
    for mk, sn in snaps.items():
        if len(sn.get("all") or []) > len(groups.get(mk, ([], []))[0]):   # считать по большей выборке
            groups[mk] = (list(sn["all"]), list(sn.get("strong") or []))
            src[mk] = sn.get("src", "")

    def q(xs: list, p: float) -> int | None:
        return _round(sorted(xs)[int(len(xs) * p)]) if len(xs) >= MIN_SAMPLE else None

    out = {}
    for mk, (allv, strong) in groups.items():
        if len(allv) < MIN_SAMPLE:
            continue
        base, st = q(allv, .25), q(strong, .25)
        out[mk] = {"base": base, "strong": max(st, base) if st else None, "median": q(allv, .5),
                   "median_strong": q(strong, .5), "n": len(allv), "n_strong": len(strong), "src": src[mk]}
    return dict(sorted(out.items(), key=lambda kv: -kv[1]["n"]))


def apply_floors(con, new: dict) -> None:
    cur = saved_floors(con)
    for mk, f in new.items():
        cur[mk] = {k: v for k, v in f.items() if k in ("base", "strong") and v}
    kv_set(con, "salary_floors", json.dumps(cur))
    kv_set(con, "salary_pending", "")
    _CACHE[0] = 0


def targets(cfg: dict, con=None) -> list[str]:
    """Страны поиска: из бота (/salary NL DE), иначе [salary] countries."""
    raw = kv_get(con or db(), "salary_countries", "")
    return json.loads(raw) if raw else [c.upper() for c in cfg.get("salary", {}).get("countries", [])]


def snapshots(con) -> dict:
    try:
        return json.loads(kv_get(con, "salary_snap", "") or "{}")
    except ValueError:
        return {}


def search_queries(cfg: dict, latin: bool) -> list[str]:
    qs = cfg.get("salary", {}).get("queries") or cfg.get("hh", {}).get("queries") or []
    return [q for q in qs if not latin or q.isascii()]


def _title_ok(cfg: dict, title: str) -> bool:
    f = cfg.get("filters", {})
    return bool(re.search(f.get("title_include") or ".", title, re.I)) and not (
        f.get("title_exclude") and re.search(f["title_exclude"], title, re.I))


def adzuna_key() -> tuple[str, str] | None:
    import os
    if os.environ.get("ADZUNA_APP_ID") and os.environ.get("ADZUNA_APP_KEY"):
        return os.environ["ADZUNA_APP_ID"], os.environ["ADZUNA_APP_KEY"]
    if ADZUNA_KEY.exists():
        d = json.loads(ADZUNA_KEY.read_text())
        return d["app_id"], d["app_key"]
    return None


def _fetch_hh(cfg: dict, area: int) -> list[tuple[str, float]]:
    t = hh.tool()
    rates = fx_rates(cfg)
    out, seen = [], set()
    for q in search_queries(cfg, False):
        res = t.api_client.get("/vacancies", {"text": q, "search_field": "name", "area": area, "per_page": 100,
                                              "only_with_salary": True, "period": 30})
        for it in res.get("items") or []:
            sal = it.get("salary") or {}
            rub = monthly_rub(sal.get("to") or sal.get("from"), sal.get("currency"), "month", rates)
            if it["id"] not in seen and rub and _title_ok(cfg, it.get("name", "")):
                seen.add(it["id"])
                out.append((it.get("name", ""), rub))
        time.sleep(0.3)
    return out


def _fetch_adzuna(cfg: dict, country: str, key: tuple[str, str]) -> list[tuple[str, float]]:
    import httpx
    rates = fx_rates(cfg)
    cur = ADZUNA[country]
    if cur not in rates:
        raise RuntimeError(f"нет курса {cur} в [salary.rates_to_rub] config.toml")
    out, seen = [], set()
    with httpx.Client(timeout=30) as c:
        for q in search_queries(cfg, True):
            r = c.get(f"https://api.adzuna.com/v1/api/jobs/{country.lower()}/search/1",
                      params={"app_id": key[0], "app_key": key[1], "what": q, "results_per_page": 50,
                              "max_days_old": 120, "salary_include_unknown": 0})
            if r.status_code in (401, 403):
                raise RuntimeError("Adzuna не принял ключ")
            r.raise_for_status()
            for j in r.json().get("results") or []:
                if str(j.get("salary_is_predicted")) == "1" or j.get("id") in seen:
                    continue
                rub = monthly_rub(j.get("salary_max") or j.get("salary_min"), cur, "year", rates)
                if rub and _title_ok(cfg, j.get("title", "")):
                    seen.add(j.get("id"))
                    out.append((j.get("title", ""), rub))
            time.sleep(0.5)
    return out


def _leaders(titles: list[str]) -> set[int]:
    """Номера руководящих ролей. Решает Claude по названиям, одним вызовом."""
    if not titles:
        return set()
    lst = "\n".join(f"{i}. {t}" for i, t in enumerate(titles))
    data = llm.extract_json(llm.ask(
        tr("Ниже названия вакансий. Какие из них руководящие роли (руководят людьми, командой или направлением: руководитель, head, lead, директор, менеджер команды и т.п.)? Ответь только JSON-списком номеров, например [0, 3]. Если таких нет: [].\n\n") + lst, "salary_roles", timeout=300))
    return {int(x) for x in data if str(x).isdigit()} if isinstance(data, list) else set()


def snapshot(cfg: dict, country: str, con=None) -> str:
    """Собрать вакансии с вилкой по стране и сохранить. Возвращает заметку для владельца ('' если всё хорошо).
    'need_key': для страны нужен ключ Adzuna."""
    con = con or db()
    if country in HH_AREAS:
        rows, src = _fetch_hh(cfg, HH_AREAS[country]), tr("hh.ru за 30 дней")
    elif country in ADZUNA:
        key = adzuna_key()
        if not key:
            return "need_key"
        if not search_queries(cfg, True):
            return tr("{p0}: нужны поисковые запросы на английском, [salary] queries в config.toml", p0=country)
        rows, src = _fetch_adzuna(cfg, country, key), tr("Adzuna за 4 месяца")
    else:
        return tr("{p0}: источника зарплат по этой стране нет, порог появится, когда наберутся вакансии из поиска.", p0=country)
    lead = _leaders([t for t, _ in rows]) if len(rows) >= MIN_SAMPLE else set()
    snaps = snapshots(con)
    snaps[country] = {"all": [r for _, r in rows], "strong": [r for i, (_, r) in enumerate(rows) if i in lead],
                      "at": time.time(), "src": src}
    kv_set(con, "salary_snap", json.dumps(snaps))
    if len(rows) < MIN_SAMPLE:
        return tr("{p0}: вакансий с вилкой мало ({p1}, нужно {p2}), порог появится по мере поиска.", p0=country, p1=len(rows), p2=MIN_SAMPLE)
    return ""


SALARY_Q = re.compile(r"salary|compensation|gehalt|salaris|salaire|salario|stipendio|wynagrodz|зарплат|оклад|доход", re.I)
PERIOD_YEAR = {"year": 1, "month": 12, "week": 52, "day": 220, "hour": 1760}


MIN_HINT = 3   # меньше вакансий с вилкой — середине рынка не верим


def _salary_rows(con, countries: set[str] | None, cur: str | None) -> list[tuple]:
    since = (datetime.now(timezone.utc) - timedelta(days=180)).isoformat()
    rows = []
    for r in con.execute("SELECT title, company, location, salary_from, salary_to, currency, salary_period, extra "
                         "FROM vacancies WHERE found_at>? AND (salary_to IS NOT NULL OR salary_from IS NOT NULL)", (since,)):
        ex = json.loads(r["extra"] or "{}")
        if countries is not None and ex.get("country", "").upper() not in countries                 and not (countries & geo.countries_in(r["location"] or "")):
            continue
        if cur and r["currency"] and r["currency"] != cur:
            continue
        lo, hi = r["salary_from"] or r["salary_to"], r["salary_to"] or r["salary_from"]
        k = PERIOD_YEAR.get((r["salary_period"] or "year").lower(), 1)
        mid = (lo + hi) / 2 * k
        if mid < 5000:   # мусор площадки (1 €, 500 €)
            continue
        rows.append((r["title"], r["company"], lo * k, hi * k, mid))
    return rows


def _similar(rows: list[tuple], title: str) -> list[tuple]:
    want = texttools.title_tokens(title)
    junior = re.compile(r"intern|werkstudent|student|praktik|stage|stagiair|trainee|junior|ausbildung|azubi", re.I)
    if not junior.search(title):   # стажёры и студенты тянут вилку вниз
        rows = [x for x in rows if not junior.search(x[0])]

    def sim(x) -> float:
        return len(want & texttools.title_tokens(x[0])) / len(want) if want else 0.0
    ranked = sorted(rows, key=lambda x: -sim(x))
    close = [x for x in ranked if sim(x) >= 0.5]
    return close if len(close) >= MIN_HINT else [x for x in ranked if sim(x) > 0][:8]


def form_hint(country: str, title: str, con=None) -> dict | None:
    """Рыночная вилка и середина для вопроса «желаемая зарплата»: брутто в год, в валюте страны. Считается по
    вакансиям из базы с вилкой от работодателя, только по похожим ролям: сначала в стране вакансии (можно несколько
    через запятую), если там меньше MIN_HINT — по всем странам с той же валютой. Данных мало — None."""
    con = con or db()
    ccs = {c.strip().upper() for c in country.split(",") if c.strip()}
    cc = next(iter(sorted(ccs)), "")
    cur = ADZUNA.get(cc) or next((c for c, k in LOCAL.items() if k == cc), None)
    use, region = _similar(_salary_rows(con, ccs, cur), title), ", ".join(sorted(ccs))
    if len(use) < MIN_HINT and cur:
        use, region = _similar(_salary_rows(con, None, cur), title), tr("все страны с валютой {p0}", p0=cur)
    if len(use) < MIN_HINT:
        return None
    mids = sorted(x[4] for x in use)

    def r5(v: float) -> int:
        return int(round(v / 5000) * 5000)
    return {"low": r5(mids[len(mids) // 4]), "high": r5(mids[min(len(mids) - 1, len(mids) * 3 // 4)]),
            "median": r5(mids[len(mids) // 2]), "n": len(use), "similar": True, "currency": cur or "",
            "region": region, "examples": [(t, c, int(lo), int(hi)) for t, c, lo, hi, _ in use[:4]]}




def estimate_hint(country: str, title: str) -> dict | None:
    """Оценка середины рынка от LLM, когда вакансий с вилкой в базе мало. Решение владельца: в вопросах о зарплате
    ставить середину рынка и его не спрашивать. Не вышло — None."""
    r = llm.run(prompts.load("salary_estimate").format(title=title, country=country), "salary-estimate",
                timeout=180, check=False)
    try:
        d = llm.extract_json(r.text or "") or {}
        med, cur = int(float(d["median"])), str(d.get("currency") or "").upper()[:3]
    except (KeyError, TypeError, ValueError, llm.LLMError) as e:
        log.warning("salary estimate failed: %s", e)
        return None
    if med <= 0 or not cur:
        return None

    def r5(v) -> int:
        return int(round(float(v) / 1000) * 1000)
    return {"low": r5(d.get("low") or med), "high": r5(d.get("high") or med), "median": r5(med), "n": 0,
            "similar": False, "estimate": True, "currency": cur, "region": country or "?", "examples": []}


def hint_or_estimate(country: str, title: str, con=None) -> dict | None:
    """Вилка по базе, а если данных мало — оценка LLM."""
    return form_hint(country, title, con) or estimate_hint(country, title)
