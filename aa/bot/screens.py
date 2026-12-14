"""Экраны меню бота и переходы между ними в одном сообщении.

Главное → Профиль (всё, что своё у каждого профиля) → Переключить профиль;
Главное → Настройка (общее для всех профилей) → Аккаунты.
Кнопки перехода: «mn:go:<экран>», сообщение меняется на месте, у каждого экрана есть «◀ Назад».
Действия (анкеты, подбор, поиск, очередь) по-прежнему пишут отдельными сообщениями.
"""
from __future__ import annotations

import html
import json

from aa.core import kv_get, load_config
from aa.i18n import tr


def back(to: str = "main") -> list:
    return [(tr("◀ Назад"), f"mn:go:{to}")]


def profile_view(con) -> tuple[str, list]:
    """Активный профиль: что в нём и кнопки всего, что у профиля своё."""
    from aa import profiles
    cfg = load_config()
    countries = cfg.get("salary", {}).get("countries") or []
    floor = cfg.get("salary", {}).get("min_rub")
    alerts = json.loads(kv_get(con, "alert_suggestions", "") or "[]")
    lines = [tr("👤 <b>Профиль «{p0}»</b>", p0=html.escape(profiles.active(con))),
             tr("Страны поиска: {p0}", p0=", ".join(countries) or tr("не заданы")),
             tr("Порог зарплаты: от {p0} ₽ в месяц", p0=f"{int(floor):,}".replace(",", " ")) if floor else tr("Порог зарплаты: не задан"),
             tr("Подобрано рассылок: {p0}", p0=len(alerts)),
             "",
             tr("Всё ниже своё у каждого профиля: факты для писем, что ищем, рассылки, каналы и компании, зарплата.")]
    rows = [[(tr("👤 О себе"), "w:facts:"), (tr("📝 Что ищем"), "w:profile:")],
            [(tr("📬 Рассылки"), "mn:alerts:"), (tr("🔎 Каналы и компании"), "w:pf_lists:")],
            [(tr("💰 Зарплата"), "mn:salary:")],
            [(tr("🔁 Переключить профиль"), "mn:go:profiles")],
            back()]
    return "\n".join(lines), rows


def profiles_view(con) -> tuple[str, list]:
    from aa import profiles
    cur, names = profiles.active(con), profiles.names()
    if cur not in names:
        names = sorted(set(names) | {cur})
    on = profiles.enabled(con)
    rows = [[(("✅ " if n == cur else "") + n, f"w:prs:{n}"),
             ((tr("🟢 в работе") if n in on else tr("⚪ выключен")), f"w:pre:{n}")] for n in names]
    rows += [[(tr("➕ Новый профиль"), "w:prn:")], back("profile")]
    return (tr("🔁 <b>Профили поиска</b>: у каждого свои критерии, факты, стиль писем, настройки поиска и оценки "
               "вакансий. Активный: <b>{p0}</b>, его настраивают кнопки бота; нажмите на профиль, чтобы переключиться. "
               "🟢 В работе: плановый поиск и формы идут по каждому такому профилю по очереди, отклики по режиму "
               "профиля (боевой или пробный); нажмите, чтобы включить или выключить.", p0=html.escape(cur)), rows)


def ai_view(con) -> tuple[str, list]:
    """Выбор языковой модели: Claude по подписке или, экспериментально, OpenAI / Gemini по ключу API."""
    from aa import keys, llm
    cur = llm.provider()
    lines = [tr("🧠 <b>ИИ</b>: сейчас <b>{p0}</b>", p0=llm.PROVIDER_NAMES[cur]),
             tr("Claude — основной и проверенный вариант (подписка Claude, вход через Claude Code)."),
             tr("OpenAI и Gemini — экспериментально: работают через свой ключ API и оплачиваются по использованию у "
                "провайдера, на настоящих ключах ещё не проверялись. Переключение действует на всё: оценку, письма, "
                "ответы, формы на сайтах, подбор каналов и рассылок.")]
    rows = []
    for p, name in llm.PROVIDER_NAMES.items():
        mark = "✅ " if p == cur else ""
        key = "" if p == "claude" or keys.get(p) else tr(" (нужен ключ)")
        rows.append([(f"{mark}{name}{key}", f"ai:{p}:")])
    rows.append(back("settings"))
    return "\n".join(lines), rows


def view(name: str, con) -> tuple[str, list] | None:
    from aa.bot import commands
    from aa.bot import setup_wizard
    if name == "main":
        return commands.main_view(con)
    if name == "profile":
        return profile_view(con)
    if name == "profiles":
        return profiles_view(con)
    if name == "settings":
        return setup_wizard.settings()
    if name == "accounts":
        return setup_wizard.accounts()
    if name == "ai":
        return ai_view(con)
    return None
