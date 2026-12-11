"""Пороги зарплаты по рынкам: для каждой страны свой общий минимум и порог для руководящих ролей.

Рынок вакансии (страну, по меркам которой платит работодатель; для удалёнки страна компании) и то, руководящая ли
роль, определяет Claude при оценке: поля market и role_family (head/lead). У вакансий, отсечённых до оценки,
рынок берётся по местной валюте (рубли: RU, тенге: KZ...); с долларами и евро без оценки рынок неизвестен.
Раз в 30 дней бот считает по собранным вакансиям вашей профессии за 120 дней, для каждой страны с 15+ вилками:
нижняя четверть верха вилки (порог) и медиана (сколько обычно платят). В выборку входят оценённые Claude не ниже 55
и отсечённые по вилке (иначе выборку завышал бы текущий порог). Предложение приходит в Telegram: «Поставить»,
«Оставить» или свои цифры. Без ответа через 3 дня ставятся подобранные.
Пороги хранятся в kv salary_floors, ₽ в месяц. Для стран без своего порога: [salary] min_rub / min_rub_strong_role.
"""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone

from .core import db, kv_get, kv_set

log = logging.getLogger("aa.salary")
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


def _floors_kv(con) -> dict:
    try:
        return json.loads(kv_get(con, "salary_floors", "") or "{}")
    except ValueError:
        return {}


def floors(cfg: dict, market: str | None = None, con=None) -> tuple[int, int]:
    """(общий минимум, минимум для руководящих ролей) для рынка, ₽ в месяц."""
    if time.time() - _CACHE[0] > 60 or con is not None:
        _CACHE[:] = [time.time(), _floors_kv(con or db())]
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
    rates = cfg.get("salary", {}).get("rates_to_rub", {})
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

    def q(xs: list, p: float) -> int | None:
        return _round(sorted(xs)[int(len(xs) * p)]) if len(xs) >= MIN_SAMPLE else None

    out = {}
    for mk, (allv, strong) in groups.items():
        if len(allv) < MIN_SAMPLE:
            continue
        base, st = q(allv, .25), q(strong, .25)
        out[mk] = {"base": base, "strong": max(st, base) if st else None, "median": q(allv, .5),
                   "median_strong": q(strong, .5), "n": len(allv), "n_strong": len(strong)}
    return dict(sorted(out.items(), key=lambda kv: -kv[1]["n"]))


def _fmt(x) -> str:
    return f"{int(x):,}".replace(",", " ") + " ₽" if x else "—"


def _apply(con, new: dict) -> None:
    cur = _floors_kv(con)
    for mk, f in new.items():
        cur[mk] = {k: v for k, v in f.items() if k in ("base", "strong") and v}
    kv_set(con, "salary_floors", json.dumps(cur))
    kv_set(con, "salary_pending", "")
    _CACHE[0] = 0


def _lines(fl: dict, m: dict | None = None) -> str:
    out = []
    for mk, f in fl.items():
        line = f"{mk}: от {_fmt(f.get('base'))}, руководящим от {_fmt(f.get('strong'))}"
        if m and mk in m:
            x = m[mk]
            line += (f"\n   обычно платят {_fmt(x['median'])}"
                     + (f", руководящим {_fmt(x['median_strong'])}" if x.get("median_strong") else "")
                     + f" · вилок {x['n']}, руководящих {x['n_strong']}")
        out.append(line)
    return "\n".join(out)


def tick(cfg: dict) -> None:
    """Из run: раз в 30 дней предложить пороги; через 3 дня без ответа применить."""
    from . import bot
    con = db()
    pend = json.loads(kv_get(con, "salary_pending", "") or "{}")
    if pend and time.time() - pend.get("at", 0) > AUTO_APPLY_DAYS * 86400:
        _apply(con, pend["floors"])
        bot.send("💰 Ответа не было, поставил пороги зарплаты по рынку:\n" + _lines(pend["floors"]) + "\nИзменить: /salary")
        return
    if pend or time.time() - float(kv_get(con, "salary_checked_at", "0") or 0) < EVERY_DAYS * 86400:
        return
    kv_set(con, "salary_checked_at", str(time.time()))
    propose(cfg, con)


def propose(cfg: dict, con=None, force: bool = False) -> str:
    """Посчитать пороги по рынкам и прислать предложение в бот. Возвращает текст (для /salary)."""
    from . import bot
    con = con or db()
    m = market(cfg, con)
    s = cfg.get("salary", {})
    default = (f"Остальные страны: от {_fmt(s.get('min_rub'))}, руководящим от {_fmt(s.get('min_rub_strong_role'))} "
               "(config.toml).")
    if not m:
        cur = _floors_kv(con)
        return ("💰 " + (_lines(cur) + "\n" if cur else "") + default
                + f"\nДля подбора по рынку мало вакансий с вилкой: нужно от {MIN_SAMPLE} по одной стране.")
    new, now, changed = {}, {}, False
    for mk, x in m.items():
        cb, cs = floors(cfg, mk, con)
        now[mk] = {"base": cb, "strong": cs}
        base = x["base"] or cb
        new[mk] = {"base": base, "strong": max(x["strong"] or cs, base)}
        changed |= abs(base - cb) / max(cb, 1) >= 0.1 or abs(new[mk]["strong"] - cs) / max(cs, 1) >= 0.1
    if not force and not changed:
        return "💰 Пороги совпадают с рынком:\n" + _lines(new)
    kv_set(con, "salary_pending", json.dumps({"floors": new, "at": time.time()}))
    text = ("💰 <b>Пороги зарплаты по рынку</b>, ₽ в месяц, верх вилки\n"
            "Порог: нижняя четверть вилок вашей профессии за 4 месяца, отдельно по странам.\n\n"
            "Сейчас:\n" + _lines(now) + "\n\nПо рынку:\n" + _lines(new, m) + f"\n\n{default}\n\n"
            "Поставить по рынку? Или пришлите свои цифры, по строке на страну: «RU 250000 / 300000».\n"
            f"Без ответа через {AUTO_APPLY_DAYS} дня поставлю цифры по рынку.")
    bot.send(text, [[("✅ Поставить", "s:apply:"), ("Оставить как есть", "s:keep:"), ("✏️ Свои цифры", "s:edit:")]])
    return text


def on_button(con, action: str) -> str:
    pend = json.loads(kv_get(con, "salary_pending", "") or "{}")
    if action == "apply" and pend:
        _apply(con, pend["floors"])
        return "✅ пороги поставлены"
    if action == "keep":
        kv_set(con, "salary_pending", "")
        return "оставил как есть"
    if action == "edit":
        kv_set(con, "await_edit", "s:")
        return "✏️ пришлите цифры по строке на страну: «RU 250000 / 300000»"
    return "предложение уже не действует"


def on_text(con, text: str) -> str:
    pend = json.loads(kv_get(con, "salary_pending", "") or "{}").get("floors") or {}
    main = next(iter(pend), "RU")
    new = {}
    for line in text.splitlines():
        mk = re.match(r"\s*([A-Za-z]{2})\b", line)
        nums = [int(x.replace(" ", "")) for x in re.findall(r"\d[\d ]{2,}\d", line)]
        if nums:
            new[(mk.group(1) if mk else main).upper()] = {"base": nums[0], "strong": max(nums[-1], nums[0])}
    if not new:
        return "Не нашёл цифр. Пример: «RU 250000 / 300000», по строке на страну."
    _apply(con, new)
    return "💰 Пороги:\n" + _lines(new)
