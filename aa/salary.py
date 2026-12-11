"""Пороги зарплаты: общий минимум и порог для руководящих ролей, подобранные по рынку.

Руководящая роль или нет, решает Claude при оценке (поле role_family: head/lead), без списков должностей.
Раз в 30 дней бот считает по собранным вакансиям вашей профессии за 120 дней, сколько платят руководителям и
остальным: нижняя четверть верхней границы вилки. Вакансии профессии: оценённые Claude не ниже 55 и те, что
подошли по названию, но отсеклись по вилке (иначе выборка завышена текущим порогом и порог полз бы вверх). Предложение приходит в Telegram:
«Поставить», «Оставить» или своя цифра. Если за 3 дня ответа нет, ставится подобранная цифра.
Действующие пороги: подобранные или ваши (в kv), иначе [salary] min_rub / min_rub_strong_role из config.toml.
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


def floors(cfg: dict, con=None) -> tuple[int, int]:
    """(общий минимум, минимум для руководящих ролей), ₽ в месяц."""
    con = con or db()
    s = cfg.get("salary", {})
    base = int(kv_get(con, "salary_min_rub", "") or s.get("min_rub", 0) or 0)
    strong = int(kv_get(con, "salary_strong_rub", "") or s.get("min_rub_strong_role", base) or base)
    return base, strong


def _rub(r, rates: dict) -> float | None:
    top = r["salary_to"] or r["salary_from"]
    rate = rates.get((r["currency"] or "").upper())
    if not top or rate is None:
        return None
    amount = float(top)
    if r["salary_period"] == "year":
        amount /= 12
    elif r["salary_period"] == "hour":
        amount *= 160
    return amount * rate


def _quartile(xs: list[float]) -> int | None:
    if len(xs) < MIN_SAMPLE:
        return None
    xs = sorted(xs)
    v = xs[len(xs) // 4]
    step = 10000 if v >= 50000 else 1000
    return int(round(v / step) * step)


def market(cfg: dict, con=None) -> dict:
    """Нижняя четверть вилок по рынку: {'base': int|None, 'strong': int|None, 'n_base': .., 'n_strong': ..}."""
    con = con or db()
    rates = cfg.get("salary", {}).get("rates_to_rub", {})
    since = (datetime.now(timezone.utc) - timedelta(days=120)).isoformat()
    base, strong = [], []
    for r in con.execute("SELECT salary_from, salary_to, currency, salary_period, brain FROM vacancies "
                         "WHERE found_at>? AND (salary_to IS NOT NULL OR salary_from IS NOT NULL) "
                         "AND (score>=55 OR status_reason LIKE 'вилка ниже порога%')", (since,)):
        rub = _rub(r, rates)
        if not rub:
            continue
        fam = (json.loads(r["brain"] or "{}").get("role_family") or "").lower()
        (strong if fam in LEAD else base).append(rub)
    return {"base": _quartile(base + strong), "strong": _quartile(strong), "n_base": len(base) + len(strong),
            "n_strong": len(strong)}


def _fmt(x: int | None) -> str:
    return f"{x:,}".replace(",", " ") + " ₽" if x else "—"


def _apply(con, base: int | None, strong: int | None) -> None:
    if base:
        kv_set(con, "salary_min_rub", str(base))
    if strong:
        kv_set(con, "salary_strong_rub", str(strong))
    kv_set(con, "salary_pending", "")


def tick(cfg: dict) -> None:
    """Из run: раз в 30 дней предложить пороги; через 3 дня без ответа применить."""
    from . import bot
    con = db()
    pend = json.loads(kv_get(con, "salary_pending", "") or "{}")
    if pend and time.time() - pend.get("at", 0) > AUTO_APPLY_DAYS * 86400:
        _apply(con, pend.get("base"), pend.get("strong"))
        bot.send(f"💰 Ответа не было, поставил пороги зарплаты по рынку: от {_fmt(pend.get('base'))}, "
                 f"для руководящих ролей от {_fmt(pend.get('strong'))}. Изменить: /salary")
        return
    if pend or time.time() - float(kv_get(con, "salary_checked_at", "0") or 0) < EVERY_DAYS * 86400:
        return
    kv_set(con, "salary_checked_at", str(time.time()))
    propose(cfg, con)


def propose(cfg: dict, con=None, force: bool = False) -> str:
    """Посчитать пороги по рынку и прислать предложение в бот. Возвращает текст (для /salary)."""
    from . import bot
    con = con or db()
    m = market(cfg, con)
    cur_base, cur_strong = floors(cfg, con)
    if not m["base"] and not m["strong"]:
        return (f"💰 Пороги сейчас: от {_fmt(cur_base)}, руководящим от {_fmt(cur_strong)}. "
                f"Для подбора по рынку мало вакансий с вилкой ({m['n_base']}, нужно от {MIN_SAMPLE}).")
    base, strong = m["base"] or cur_base, m["strong"] or cur_strong
    strong = max(strong, base)   # руководящим не меньше общего минимума
    close = lambda a, b: b and abs(a - b) / b < 0.1   # noqa: E731
    if not force and close(base, cur_base) and close(strong, cur_strong):
        return f"💰 Пороги совпадают с рынком: от {_fmt(cur_base)}, руководящим от {_fmt(cur_strong)}."
    kv_set(con, "salary_pending", json.dumps({"base": base, "strong": strong, "at": time.time()}))
    text = (f"💰 <b>Пороги зарплаты по рынку</b>\nПо {m['n_base']} вакансиям вашей профессии с вилкой за 4 месяца "
            f"(руководящих {m['n_strong']}): нижняя четверть вилок.\n\n"
            f"Общий минимум: сейчас {_fmt(cur_base)}, по рынку {_fmt(m['base'])}\n"
            f"Руководящие роли: сейчас {_fmt(cur_strong)}, по рынку {_fmt(m['strong'])}\n\n"
            f"Поставить {_fmt(base)} и {_fmt(strong)}? Или пришлите свои цифры: «300000» или «300000 / 400000». "
            f"Без ответа через {AUTO_APPLY_DAYS} дня поставлю цифры по рынку.")
    bot.send(text, [[("✅ Поставить", "s:apply:"), ("Оставить как есть", "s:keep:"), ("✏️ Свои цифры", "s:edit:")]])
    return text


def on_button(con, action: str) -> str:
    pend = json.loads(kv_get(con, "salary_pending", "") or "{}")
    if action == "apply" and pend:
        _apply(con, pend.get("base"), pend.get("strong"))
        return "✅ пороги поставлены"
    if action == "keep":
        kv_set(con, "salary_pending", "")
        return "оставил как есть"
    if action == "edit":
        kv_set(con, "await_edit", "s:")
        return "✏️ пришлите цифры: «300000» или «300000 / 400000»"
    return "предложение уже не действует"


def on_text(con, text: str) -> str:
    nums = [int(x.replace(" ", "")) for x in re.findall(r"\d[\d ]{3,}", text)]
    if not nums:
        return "Не нашёл цифр. Пример: «300000» или «300000 / 400000»."
    base, strong = nums[0], max(nums[1] if len(nums) > 1 else nums[0], nums[0])
    _apply(con, base, strong)
    return f"💰 Пороги: от {_fmt(base)}, для руководящих ролей от {_fmt(strong)}."
